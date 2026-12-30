#!/usr/bin/env python3
"""Move a legacy static page onto design system v4.

    python scripts/ds_migrate.py static/guides/*.html
    python scripts/ds_migrate.py --header='cta-href="#signup" cta-label="Join"' static/for-x.html

Per page:
  1. Remaps the legacy slate/blue palette to v4 tokens (see COLOR_MAP) in
     <style> blocks and in inline style="" attributes outside <svg>.
  2. Deletes the page's own header/footer CSS rules (the shared shell
     replaces them).
  3. Scopes diagram <style> blocks (inline-SVG class sheets) under `svg`,
     so classes like .subtitle stop restyling the page's own text.
  4. Replaces the page's <header>/<footer> with ow:header / ow:footer
     markers and adds an ow:head marker; then run scripts/apply_shell.py.

Idempotent: a page that already has ow: markers is skipped.
"""
import re
import sys
from pathlib import Path

COLOR_MAP = {
    # surfaces
    "#0f172a": "var(--ow-bg)", "#111827": "var(--ow-bg)", "#0a0e1a": "var(--ow-bg)", "#060d1a": "var(--ow-bg)", "#020617": "var(--ow-bg)",
    "#0d1117": "var(--ow-bg)", "#1f2937": "var(--ow-line-2)", "#374151": "var(--ow-line-3)",
    "#0f1e35": "var(--ow-surface)", "#162032": "var(--ow-surface-2)", "#131d30": "var(--ow-surface-2)",
    "#1e293b": "var(--ow-surface)", "#1a2744": "var(--ow-surface-2)", "#1e3a5f": "var(--ow-surface-3)",
    # lines
    "#334155": "var(--ow-line-2)", "#475569": "var(--ow-line-3)",
    # text
    "#f1f5f9": "var(--ow-text)", "#f8fafc": "var(--ow-text)", "#e2e8f0": "var(--ow-text)",
    "#cbd5e1": "#d4d4d8", "#94a3b8": "var(--ow-text-2)", "#64748b": "var(--ow-text-3)",
    # accent: legacy blue and purple become the one orange accent
    "#3b82f6": "var(--ow-accent)", "#60a5fa": "var(--ow-accent-2)", "#2563eb": "var(--ow-accent-hover)", "#d97706": "var(--ow-accent-hover)",
    "#a78bfa": "var(--ow-accent-2)",
    "#8b5cf6": "var(--ow-accent-2)", "#f97316": "var(--ow-accent)",
    # status
    "#22c55e": "var(--ow-ok)", "#10b981": "var(--ow-ok)",
    "#fbbf24": "var(--ow-warn)", "#f59e0b": "var(--ow-warn)",
    "#ef4444": "var(--ow-bad)",
}
RGBA_MAP = [
    (re.compile(r"rgba\(\s*59\s*,\s*130\s*,\s*246\s*,"), "rgba(249,115,22,"),   # blue -> orange
    (re.compile(r"rgba\(\s*139\s*,\s*92\s*,\s*246\s*,\s*[\d.]+\s*\)"), "rgba(249,115,22,0.04)"),  # purple wash
    (re.compile(r"rgba\(\s*148\s*,\s*163\s*,\s*184\s*,"), "rgba(255,255,255,"),  # slate wash
    (re.compile(r"rgba\(\s*6\s*,\s*13\s*,\s*26\s*,"), "rgba(9,9,11,"),            # navy glass
]
# Landing pages paint orange->amber gradients through --fire2; v4 has one
# solid accent, so the gradient partner becomes the accent too.
PRE_MAP = [(re.compile(r"--fire2:\s*#f59e0b"), "--fire2: #f97316"),
           # homepage: amber --accent drove every primary button
           (re.compile(r"--accent:\s*#f59e0b"), "--accent: #f97316"),
           (re.compile(r"linear-gradient\(135deg,\s*#f59e0b,\s*#d97706\)"), "#f97316")]
FONT_RE = re.compile(r"font-family:\s*(?![^;}]*(?:[Mm]ono|var\(--ow-font\)))[^;}]+")
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
SHELL_SEL = re.compile(r"^(header|footer|nav)\b|^\.(header|logo|header-content|header-inner|header-cta|nav-links|nav-logo|nav-cta|nav-content|nav-dropdown|nav-drop-trigger|mega-[a-z-]+|login-link|footer)\b")


def remap_colors(css):
    for rx, rep in PRE_MAP:
        css = rx.sub(rep, css)
    css = HEX_RE.sub(lambda m: COLOR_MAP.get(m.group(0).lower(), m.group(0)), css)
    for rx, rep in RGBA_MAP:
        css = rx.sub(rep, css)
    return css


def _rules(css):
    """Yield (prelude, body) for top-level rules; body keeps nesting."""
    i, n = 0, len(css)
    while i < n:
        j = css.find("{", i)
        if j == -1:
            tail = css[i:]
            if tail.strip():
                yield (tail, None)
            return
        depth, k = 1, j + 1
        while k < n and depth:
            depth += {"{": 1, "}": -1}.get(css[k], 0)
            k += 1
        yield (css[i:j], css[j + 1:k - 1])
        i = k


def _is_shell(prelude):
    prelude = re.sub(r"/\*[\s\S]*?\*/", "", prelude)
    sels = [s.strip() for s in prelude.split(",") if s.strip()]
    return bool(sels) and all(SHELL_SEL.search(s) for s in sels)


def strip_shell_rules(css):
    out = []
    for prelude, body in _rules(css):
        if body is None:
            out.append(prelude)
        elif prelude.strip().startswith("@media"):
            inner = strip_shell_rules(body)
            if inner.strip():
                out.append("%s{%s}" % (prelude, inner))
        elif not _is_shell(prelude):
            out.append("%s{%s}" % (prelude, body))
    return "".join(out)


def scope_svg(css):
    out = []
    for prelude, body in _rules(css):
        if body is None:
            out.append(prelude)
            continue
        sels = ", ".join("svg " + s.strip() for s in prelude.split(",") if s.strip())
        out.append("\n    %s {%s}" % (sels, body))
    return "".join(out) + "\n  "


def is_svg_sheet(css):
    return "fill:" in css and not re.search(r"(?<![.\w-])body\s*\{", css)


def migrate(txt, header_attrs=""):
    if "<!-- ow:" in txt:
        return txt, False

    def style_block(m):
        css = m.group(2)
        css = scope_svg(remap_colors(css)) if is_svg_sheet(css) else strip_shell_rules(FONT_RE.sub("font-family: var(--ow-font)", remap_colors(css)))
        return m.group(1) + css + m.group(3)
    txt = re.sub(r"(<style[^>]*>)([\s\S]*?)(</style>)", style_block, txt)

    # inline styles outside <svg>
    parts = re.split(r"(<svg[\s\S]*?</svg>)", txt)
    for i, part in enumerate(parts):
        if not part.startswith("<svg"):
            parts[i] = re.sub(r'style="([^"]*)"', lambda m: 'style="%s"' % remap_colors(m.group(1)), part)
    txt = "".join(parts)

    marker = "<!-- ow:header%s --><!-- /ow:header -->" % (header_attrs and " " + header_attrs or "")
    txt, nh = re.subn(r"<header[\s>][\s\S]*?</header>", marker, txt, count=1)
    if not nh:  # a top-level <nav> straight after <body> is the page header
        txt, nh = re.subn(r"(<body[^>]*>(?:\s*(?:<!--[\s\S]*?-->|<noscript>[\s\S]*?</noscript>))*\s*)<nav[\s>][\s\S]*?</nav>",
                          lambda m: m.group(1) + marker, txt, count=1)
    txt, nf = re.subn(r"<footer[\s>][\s\S]*?</footer>", "<!-- ow:footer --><!-- /ow:footer -->", txt, count=1)
    if not nh:
        txt = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + "\n" + marker, txt, count=1)
    if not nf:
        txt = txt.replace("</body>", "<!-- ow:footer --><!-- /ow:footer -->\n</body>", 1)
    head_style = txt.find("<style", 0, txt.find("</head>"))
    at = head_style if head_style != -1 else txt.find("</head>")
    txt = txt[:at] + "<!-- ow:head --><!-- /ow:head -->\n    " + txt[at:]
    return txt, True


def main(argv):
    header_attrs = ""
    if argv and argv[0].startswith("--header="):
        header_attrs, argv = argv[0][len("--header="):], argv[1:]
    n = 0
    for p in argv:
        f = Path(p)
        new, changed = migrate(f.read_text(encoding="utf-8"), header_attrs)
        if changed:
            f.write_text(new, encoding="utf-8")
            n += 1
    print("migrated %d page(s); now run scripts/apply_shell.py" % n)


if __name__ == "__main__":
    main(sys.argv[1:])
