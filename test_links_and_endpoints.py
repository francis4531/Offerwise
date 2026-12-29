"""test_links_and_endpoints.py — v5.89.364

* url_for('for_inspectors_landing') in the Inspector Pro checkout named a
  blueprint route without its 'inspector.' prefix. url_for raised BuildError,
  so every Inspector Pro checkout returned 500.
* Internal links that 404ed: five cards on /guides (left pointing at
  /guides/*-nationwide-* URLs that never existed), a guide's "California TDS
  Guide" link, the admin relabel page's retrain link, a game's favicon, and
  *.html links on two homepage variants.
"""
import ast
import glob
import os
import re

from app import app as flask_app
from models import User

HERE = os.path.dirname(os.path.abspath(__file__))
_SKIP_DIRS = ('venv', '.venv', 'alembic', 'node_modules', 'tests')


def _py_sources():
    for f in glob.glob(os.path.join(HERE, '**', '*.py'), recursive=True):
        rel = os.path.relpath(f, HERE)
        if rel.startswith(_SKIP_DIRS) or os.path.basename(rel).startswith('test_') \
                or 'site-packages' in rel or rel == 'conftest.py':
            continue
        try:
            yield rel, ast.parse(open(f, encoding='utf-8').read())
        except (SyntaxError, UnicodeDecodeError):
            continue


def test_url_for_names_real_endpoints():
    bad = []
    for rel, tree in _py_sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
            arg = node.args[0]
            if name != 'url_for' or not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                continue
            if arg.value.startswith('.'):
                continue  # blueprint-relative; resolved at request time
            if arg.value not in flask_app.view_functions:
                bad.append(f'{rel}:{node.lineno}: url_for({arg.value!r})')
    for f in glob.glob(os.path.join(HERE, 'templates', '**', '*.html'), recursive=True):
        for i, line in enumerate(open(f, encoding='utf-8', errors='ignore'), 1):
            for ep in re.findall(r"url_for\(\s*['\"]([\w.]+)['\"]", line):
                if ep not in flask_app.view_functions:
                    bad.append(f'{os.path.relpath(f, HERE)}:{i}: url_for({ep!r})')
    assert not bad, 'url_for() names endpoints that do not exist:\n' + '\n'.join(bad)


def test_current_user_attributes_exist():
    bad = []
    with flask_app.app_context():
        for rel, tree in _py_sources():
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                        and node.value.id == 'current_user' and not isinstance(node.ctx, ast.Store)
                        and not hasattr(User, node.attr)):
                    bad.append(f'{rel}:{node.lineno}: current_user.{node.attr}')
    assert not bad, 'current_user attributes User does not have:\n' + '\n'.join(bad)


_LINK = re.compile(r"""(?:href|src|action)\s*=\s*["'](/[^"'#?\s{}$]*)["']""")
_NAV = re.compile(r"""(?:location(?:\.href)?\s*=|location\.assign\(|window\.open\()\s*["'](/[^"'#?\s{}$+]*)["']""")


def test_internal_page_links_resolve():
    paths = {}
    files = glob.glob(os.path.join(HERE, 'static', '**', '*.html'), recursive=True) \
        + glob.glob(os.path.join(HERE, 'templates', '**', '*.html'), recursive=True)
    for f in files:
        src = open(f, encoding='utf-8', errors='ignore').read()
        for m in list(_LINK.finditer(src)) + list(_NAV.finditer(src)):
            p = m.group(1)
            # '//' is protocol-relative; '/api/' is covered elsewhere; a trailing
            # '/' means the rest of the URL is appended at runtime.
            if p.startswith(('//', '/api/')) or (p.endswith('/') and p != '/'):
                continue
            paths.setdefault(p, set()).add(os.path.relpath(f, HERE))
    flask_app.config['TESTING'] = True
    broken = []
    with flask_app.test_client() as c:
        for p, srcs in sorted(paths.items()):
            if c.get(p).status_code == 404:
                broken.append(f'{p}  (in {", ".join(sorted(srcs))})')
    assert not broken, 'Internal links that 404:\n' + '\n'.join(broken)


def test_inspector_pro_cancel_url_builds():
    from flask import url_for
    with flask_app.test_request_context('/'):
        assert url_for('inspector.for_inspectors_landing', _external=True).endswith('/for-inspectors')
