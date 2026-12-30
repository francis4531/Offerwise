#!/usr/bin/env python3
"""Stamp the shared OfferWise shell (design system v4) into static pages.

A page opts in by containing marker pairs:

    <!-- ow:head -->    ... <!-- /ow:head -->     inside <head>
    <!-- ow:header -->  ... <!-- /ow:header -->   first thing in <body>
    <!-- ow:footer -->  ... <!-- /ow:footer -->   last thing before scripts

Everything between a marker pair is replaced with the canonical markup
below. A page whose main call to action is not buyer signup (e.g. the
professional landing pages) can retarget the header's primary button:

    <!-- ow:header cta-href="#signup" cta-label="Join the network" -->
 Edit the shell HERE, then run:

    python scripts/apply_shell.py            # rewrite opted-in pages
    python scripts/apply_shell.py --check    # exit 1 if any page drifted

`?v=` cache-busting stamps are ignored by --check, because
scripts/stamp_assets.py rewrites them on every release.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"

HEAD = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/ow-ds.css">
"""

MENU_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" '
             'aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg>')

HEADER = """
<header class="ow-nav">
  <div class="ow-nav-inner">
    <a href="/" class="ow-logo" aria-label="OfferWise home">Offer<span>Wise</span></a>
    <nav class="ow-nav-links" aria-label="Primary">
      <a href="/#how-it-works">How it works</a>
      <a href="/sample-analysis">Sample report</a>
      <a href="/pricing">Pricing</a>
      <a href="/guides">Guides</a>
    </nav>
    <div class="ow-nav-actions" id="nav-actions">
      <a href="/login" class="ow-btn ow-btn-ghost">Sign in</a>
      <a href="/login?signup" class="ow-btn ow-btn-light">Start free</a>
    </div>
    <details class="ow-nav-menu">
      <summary aria-label="Menu">%s</summary>
      <div class="ow-nav-menu-panel">
        <a href="/#how-it-works">How it works</a>
        <a href="/sample-analysis">Sample report</a>
        <a href="/pricing">Pricing</a>
        <a href="/guides">Guides</a>
        <hr>
        <a href="/login">Sign in</a>
      </div>
    </details>
  </div>
</header>
""" % MENU_ICON

FOOTER = """
<footer class="ow-footer">
  <div class="ow-footer-inner">
    <div class="ow-footer-grid">
      <div class="ow-footer-brand">
        <a href="/" class="ow-logo">Offer<span>Wise</span></a>
        <p>Cross-checks the inspection against the seller's disclosure and tells you what to offer.</p>
      </div>
      <div>
        <h4>Product</h4>
        <ul>
          <li><a href="/#how-it-works">How it works</a></li>
          <li><a href="/sample-analysis">Sample report</a></li>
          <li><a href="/pricing">Pricing</a></li>
          <li><a href="/free-tools">Free tools</a></li>
          <li><a href="/comparison">Benchmark</a></li>
        </ul>
      </div>
      <div>
        <h4>Resources</h4>
        <ul>
          <li><a href="/guides">Homebuyer guides</a></li>
          <li><a href="/guides/how-to-read-inspection-report">Reading an inspection</a></li>
          <li><a href="/guides/negotiate-after-inspection">Negotiating repairs</a></li>
          <li><a href="/risk">Bay Area risk reports</a></li>
          <li><a href="https://www.reddit.com/r/offerwiseAi/" target="_blank" rel="noopener">Community</a></li>
        </ul>
      </div>
      <div>
        <h4>Professionals</h4>
        <ul>
          <li><a href="/for-inspectors">Inspectors</a></li>
          <li><a href="/for-agents">Agents</a></li>
          <li><a href="/for-contractors">Contractors</a></li>
          <li><a href="/for-appraisers">Appraisers</a></li>
        </ul>
      </div>
      <div>
        <h4>Enterprise</h4>
        <ul>
          <li><a href="/for-lenders">Lenders</a></li>
          <li><a href="/for-title-companies">Title companies</a></li>
          <li><a href="/for-insurance">Insurance</a></li>
          <li><a href="/enterprise">Enterprise API</a></li>
          <li><a href="/api/docs">API docs</a></li>
        </ul>
      </div>
      <div>
        <h4>Company</h4>
        <ul>
          <li><a href="/contact">Contact</a></li>
          <li><a href="/terms">Terms</a></li>
          <li><a href="/privacy">Privacy</a></li>
          <li><a href="/disclaimer">Disclaimer</a></li>
        </ul>
      </div>
    </div>
    <div class="ow-footer-base">
      <p>&copy; 2026 OfferWise. All rights reserved.</p>
      <p>OfferScore&trade; Patent Pending. Not a substitute for a professional inspection.</p>
    </div>
  </div>
</footer>
"""

BLOCKS = {"head": HEAD, "header": HEADER, "footer": FOOTER}
STAMP_RE = re.compile(r"\?v=[^\"'\s>]*")


def _block_re(name):
    return re.compile(r"(<!-- ow:%s(?: [^>]*?)? -->)([\s\S]*?)(<!-- /ow:%s -->)" % (name, name))


ATTR_RE = re.compile(r'([a-z-]+)="([^"]*)"')
DEFAULT_CTA = '<a href="/login?signup" class="ow-btn ow-btn-light">Start free</a>'


def _header_for(marker):
    attrs = dict(ATTR_RE.findall(marker))
    if "cta-href" not in attrs:
        return HEADER
    cta = '<a href="%s" class="ow-btn ow-btn-light">%s</a>' % (attrs["cta-href"], attrs.get("cta-label", "Get started"))
    return HEADER.replace(DEFAULT_CTA, cta)


def opted_in_pages():
    for f in sorted(STATIC.rglob("*.html")):
        txt = f.read_text(encoding="utf-8")
        if "<!-- ow:" in txt:
            yield f, txt


def render(txt):
    for name, body in BLOCKS.items():
        if name == "header":
            txt = _block_re(name).sub(lambda m: m.group(1) + _header_for(m.group(1)) + m.group(3), txt)
        else:
            txt = _block_re(name).sub(lambda m: m.group(1) + body + m.group(3), txt)
    return txt


def _norm(s):
    return STAMP_RE.sub("", s)


def main(argv):
    check = "--check" in argv
    drift, written = [], 0
    for f, txt in opted_in_pages():
        missing = [n for n in BLOCKS if not re.search(r"<!-- ow:%s(?: [^>]*?)? -->" % n, txt)]
        if missing:
            drift.append("%s: missing markers %s" % (f.relative_to(ROOT), ", ".join(missing)))
            continue
        new = render(txt)
        if check:
            if _norm(new) != _norm(txt):
                drift.append("%s: shell out of date" % f.relative_to(ROOT))
        elif new != txt:
            f.write_text(new, encoding="utf-8")
            written += 1
    if drift:
        print("\n".join(drift))
        if check:
            print("Run: python scripts/apply_shell.py")
        return 1
    print("shell: %s" % ("all pages in sync" if check else "%d page(s) updated" % written))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
