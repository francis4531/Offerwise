"""
test_frontend_house_style.py: house-style guard for user-facing frontend copy.

Mirrors the dash check in scripts/check_frontend.js so pytest catches the same
regressions. Rules:

  1. No em dash, en dash, "\\u2014" / "\\u2013" escapes, or &mdash; / &ndash;
     entities outside comments in static/*.html, static/*.js, static/js/*.js
     and templates/*.html. Admin pages, debug.html, mockups, roadmap and
     persona-matrix are out of scope. Files listed in PENDING_SWEEP inside
     scripts/check_frontend.js have not been cleaned yet and are skipped; the
     list is read from that script so there is exactly one source of truth.
  2. No "people", "person" or "demo" in visible copy of the swept pages.
     Element ids / classes / selectors (demo-step, #product-demo) are allowed.
  3. No literal "\\\\u00B7" or "\\\\u2014" (double-escaped) in static/app.html,
     which would print the escape sequence instead of the character.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))

DASH_RE = re.compile(r'\u2014|\u2013|\\u2014|\\u2013|&mdash;|&ndash;')
EXCLUDE_RE = re.compile(
    r'^static/(admin[^/]*\.html|debug\.html|[^/]*mockup[^/]*|[^/]*roadmap[^/]*|persona-matrix\.html)$'
)

# Pages swept in the house-style pass; rule 2 applies to these.
SWEPT_PAGES = [
    'static/app.html', 'static/index.html', 'static/pricing.html', 'static/dashboard.html',
    'static/analyze.html', 'static/risk-check.html', 'static/onboarding.html', 'static/try.html',
    'templates/shared_opinion.html', 'static/ask-widget.js', 'static/js/compliance.js',
]


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


def strip_comments(src):
    """Blank out <!-- -->, /* */ and // comments, preserving line numbers."""
    def blank(m):
        return re.sub(r'[^\n]', ' ', m.group(0))
    src = re.sub(r'<!--[\s\S]*?-->', blank, src)
    src = re.sub(r'/\*[\s\S]*?\*/', blank, src)
    out = []
    for line in src.split('\n'):
        idx = 0
        while True:
            k = line.find('//', idx)
            if k < 0:
                break
            before = line[:k]
            at_start = k == 0 or before[-1] in ' \t'
            balanced = all(before.count(q) % 2 == 0 for q in '"\'`')
            if at_start and balanced:
                line = before + ' ' * (len(line) - k)
                break
            idx = k + 2
        out.append(line)
    return '\n'.join(out)


def pending_sweep():
    js = _read('scripts/check_frontend.js')
    m = re.search(r'const PENDING_SWEEP = \[([\s\S]*?)\];', js)
    assert m, 'PENDING_SWEEP list missing from scripts/check_frontend.js'
    return set(re.findall(r"'([^']+)'", m.group(1)))


def house_style_files():
    files = []
    for d, pat in (('static', r'\.(html|js)$'), ('static/js', r'\.js$'), ('templates', r'\.html$')):
        full = os.path.join(ROOT, d)
        if not os.path.isdir(full):
            continue
        for f in os.listdir(full):
            if re.search(pat, f):
                files.append(d + '/' + f)
    return sorted(f for f in files if not EXCLUDE_RE.match(f))


def dash_violations(rel):
    hits = []
    for i, line in enumerate(strip_comments(_read(rel)).split('\n'), 1):
        if re.match(r'\s*console\.', line):
            continue
        if DASH_RE.search(line):
            hits.append('%s:%d: %s' % (rel, i, line.strip()[:120]))
    return hits


class TestNoDashes(unittest.TestCase):
    def test_no_em_or_en_dashes_in_guarded_frontend_files(self):
        skip = pending_sweep()
        problems = []
        for rel in house_style_files():
            if rel in skip:
                continue
            problems.extend(dash_violations(rel))
        self.assertEqual(problems, [], 'em/en dashes in user-facing copy:\n' + '\n'.join(problems[:40]))

    def test_pending_sweep_entries_exist(self):
        # A stale entry means a file was deleted or renamed; keep the list honest.
        for rel in sorted(pending_sweep()):
            self.assertTrue(os.path.exists(os.path.join(ROOT, rel)), 'PENDING_SWEEP lists missing file ' + rel)


class TestVocabulary(unittest.TestCase):
    WORD_RE = re.compile(r'(?<![#.\-_\'"/])\b(people|person|demo)\b(?![\-_])', re.I)

    def test_no_people_person_demo_in_visible_copy(self):
        problems = []
        for rel in SWEPT_PAGES:
            if not os.path.exists(os.path.join(ROOT, rel)):
                continue
            for i, line in enumerate(strip_comments(_read(rel)).split('\n'), 1):
                if re.match(r'\s*console\.', line):
                    continue
                for m in self.WORD_RE.finditer(line):
                    problems.append('%s:%d: %s' % (rel, i, line.strip()[:120]))
        self.assertEqual(problems, [], 'use "users"/"admin", never "people"/"person"; no "demo" wording:\n' + '\n'.join(problems[:40]))


class TestAppHtmlEscapes(unittest.TestCase):
    def test_no_double_escaped_unicode_in_app_html(self):
        src = _read('static/app.html')
        for bad in ('\\\\u00B7', '\\\\u2014', '\\\\u2013'):
            self.assertNotIn(bad, src, 'double-escaped %s would print literally in the report' % bad)


if __name__ == '__main__':
    unittest.main()
