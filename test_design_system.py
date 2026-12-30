"""Design system v4 guards (v5.89.367).

The shared header/footer markup lives in scripts/apply_shell.py and is
stamped into opted-in pages. These tests fail if a page drifts from the
canonical shell, or if a migrated page brings back the legacy palette.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
GUIDES = sorted((STATIC / "guides").glob("*.html"))
SHELL_PAGES = sorted(f for f in STATIC.rglob("*.html") if "<!-- ow:header" in f.read_text())
EXPECTED = (GUIDES + sorted((STATIC / "risk").glob("*.html")) +
            [STATIC / n for n in ("index.html", "pricing.html", "for-inspectors.html",
                                  "for-agents.html", "for-contractors.html", "enterprise.html")])
LEGACY = ["#0f172a", "#1e293b", "#3b82f6", "#2563eb", "#334155"]


def _without_svg(txt):
    return re.sub(r"<svg[\s\S]*?</svg>", "", txt)


def test_shell_in_sync():
    r = subprocess.run([sys.executable, "scripts/apply_shell.py", "--check"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_shell_pages_have_all_markers_and_one_header_footer():
    for f in SHELL_PAGES:
        txt = f.read_text()
        for m in ("ow:head", "ow:header", "ow:footer"):
            assert re.search(r"<!-- %s(?: [^>]*?)? -->" % m, txt), "%s missing %s" % (f.name, m)
        assert txt.count('<header class="ow-nav">') == 1, f.name
        assert txt.count('<footer class="ow-footer">') == 1, f.name
        assert txt.count("<header") == 1 and txt.count("<footer") == 1, f.name
        assert '/static/ow-ds.css' in txt, f.name


def test_shell_links_resolve_to_static_pages():
    sys.path.insert(0, str(ROOT / "scripts"))
    from apply_shell import HEADER, FOOTER
    for href in set(re.findall(r'href="(/[^"#?]*)', HEADER + FOOTER)):
        if href in ("/", "/login") or href.startswith("/api/"):
            continue
        p = href.strip("/")
        assert (STATIC / (p + ".html")).exists() or (STATIC / p / "index.html").exists(), href


def test_migrated_pages_have_no_legacy_palette_outside_diagrams():
    for f in SHELL_PAGES:
        body = _without_svg(f.read_text())
        # diagram <style> sheets are scoped under `svg` and may keep their colors
        body = re.sub(r"<style>(?:(?!</style>)[\s\S])*?svg \.[\s\S]*?</style>", "", body)
        low = body.lower()
        hits = [c for c in LEGACY if c in low]
        assert not hits, "%s still uses %s" % (f.name, hits)


def test_diagram_styles_are_scoped():
    for f in GUIDES:
        for css in re.findall(r"<style>([\s\S]*?)</style>", f.read_text()):
            if "fill:" in css and "body" not in css:
                rules = [r.strip() for r in re.findall(r"([^{}]+)\{", css)]
                assert all(r.startswith("svg ") for r in rules if r), f.name


def test_tokens_defined_once_in_ds_css():
    css = (STATIC / "ow-ds.css").read_text()
    for t in ("--ow-bg", "--ow-text", "--ow-text-2", "--ow-accent", "--ow-ok", "--ow-warn", "--ow-bad"):
        assert re.search(r"%s\s*:" % re.escape(t), css), t


def test_stage_one_and_two_pages_are_on_the_shell():
    missing = [str(f.relative_to(ROOT)) for f in EXPECTED if f not in SHELL_PAGES]
    assert not missing, missing


def test_landing_pages_keep_their_own_header_cta():
    want = {"for-inspectors.html": "#signup", "for-agents.html": "#signup",
            "for-contractors.html": "#signup", "enterprise.html": "#get-access",
            "index.html": "/login?signup"}
    for name, href in want.items():
        txt = (STATIC / name).read_text()
        assert 'href="%s" class="ow-btn ow-btn-light"' % href in txt, name


# ── Stage 3 (v5.89.368): signed-in app, account, auth and checkout pages ──
STAGE3 = [STATIC / n for n in (
    "app.html", "settings.html", "dashboard.html", "login.html", "onboarding.html",
    "contact.html", "404.html", "500.html", "compare.html", "payment-success.html",
    "payment-cancel.html", "checkout.html", "post-close-survey.html")] + [
    STATIC / "results-theme.css", STATIC / "ow-system.css",
    STATIC / "js" / "compliance.js", STATIC / "ask-widget.js", STATIC / "exit-feedback.js"]
LEGACY_BLUE = re.compile(r"#(?:3b82f6|2563eb|60a5fa)\b|rgba\(\s*59\s*,\s*130\s*,\s*246", re.I)


def test_stage3_has_no_legacy_blue_or_slate():
    for f in STAGE3:
        txt = f.read_text()
        assert not LEGACY_BLUE.search(txt), "%s still uses legacy blue" % f.name
        low = txt.lower()
        hits = [c for c in ("#0f172a", "#1e293b", "#334155") if c in low]
        assert not hits, "%s still uses %s" % (f.name, hits)


def test_stage3_retheme_is_idempotent():
    sys.path.insert(0, str(ROOT / "scripts"))
    from ds_retheme import retheme
    for f in STAGE3:
        txt = f.read_text()
        assert retheme(txt) == txt, "%s drifts from scripts/ds_retheme.py" % f.name


def test_stage3_one_font():
    for f in STAGE3:
        txt = f.read_text()
        assert "DM Serif Display'," not in txt and "'DM Sans'," not in txt, f.name
        assert "family=DM+" not in txt, f.name


def test_ow_system_tokens_match_v4():
    css = (STATIC / "ow-system.css").read_text()
    assert re.search(r"--accent:\s*#f97316", css)
    assert re.search(r"--text-3:\s*#8a8a93", css), "v3 --text-3 #666 failed AA"


def test_report_light_theme_overrides_present():
    app = (STATIC / "app.html").read_text()
    for needle in ('.ow-results[data-theme="light"] .ow-logo',
                   '.ow-results[data-theme="light"] .ow-report-tab.is-active',
                   '[style*="background: rgba(9, 9, 11"]',
                   '--ow-muted:      #71717a;'):
        assert needle in app, needle
