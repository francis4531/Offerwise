"""test_model_kwargs_and_frontend_routes.py — v5.89.363

Two more classes of bug that only show up when the code path runs:

1. Keyword arguments naming columns the model does not have.
   * Analysis.query.filter_by(inspector_report_id=...) — Analysis has no such
     column. /api/inspector/impact returned 500 for every inspector with a
     report; the monthly impact stats were always 0.
   * CreditTransaction(reason=..., balance_after=...) — the post-close survey
     reward raised TypeError and was only logged.
   * Admin persona seeding: User(email_verified=...), Inspector(email=...);
     workflow bug filing: Bug(suite=...).
2. Pages posting to endpoints that do not exist. The two games and the
   analyze page captured emails with /api/game-email and /api/waitlist, both
   404, while showing "You're in!" / "Sent!".
"""
import ast
import glob
import json
import os
import re
import uuid
from datetime import datetime

import pytest

from app import app as flask_app
from models import db, User, Inspector, InspectorReport, PostCloseSurvey, CreditTransaction

HERE = os.path.dirname(os.path.abspath(__file__))
_SKIP_DIRS = ('venv', '.venv', 'alembic', 'node_modules', 'tests')


def _source_files():
    for f in glob.glob(os.path.join(HERE, '**', '*.py'), recursive=True):
        rel = os.path.relpath(f, HERE)
        if rel.startswith(_SKIP_DIRS) or os.path.basename(rel).startswith('test_') \
                or 'site-packages' in rel or rel == 'conftest.py':
            continue
        yield rel, f


def test_model_constructors_and_filter_by_use_real_columns():
    mappers = {}
    for m in db.Model.registry.mappers:
        mappers[m.class_.__name__] = m
    bad = []
    with flask_app.app_context():
        for rel, path in _source_files():
            try:
                tree = ast.parse(open(path, encoding='utf-8').read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn, model, kind = node.func, None, None
                if isinstance(fn, ast.Name) and fn.id in mappers:
                    model, kind = fn.id, 'constructor'
                elif isinstance(fn, ast.Attribute) and fn.attr == 'filter_by':
                    v = fn.value
                    if (isinstance(v, ast.Attribute) and v.attr == 'query'
                            and isinstance(v.value, ast.Name) and v.value.id in mappers):
                        model, kind = v.value.id, 'filter_by'
                if not model:
                    continue
                known = set(mappers[model].attrs.keys())
                for kw in node.keywords:
                    if kw.arg and kw.arg not in known and not hasattr(mappers[model].class_, kw.arg):
                        bad.append(f'{rel}:{node.lineno}: {kind} {model}({kw.arg}=...)')
    assert not bad, 'Keyword arguments naming columns the model lacks:\n' + '\n'.join(sorted(bad))


_FETCH_LITERAL = re.compile(r"""fetch\(\s*(?:apiUrl\(\s*)?(['"])(/api/[^'"]*)\1\s*(\+)?""")


def test_literal_frontend_api_urls_have_routes():
    from werkzeug.exceptions import MethodNotAllowed, NotFound
    from werkzeug.routing import RequestRedirect
    adapter = flask_app.url_map.bind('localhost')
    missing = []
    files = glob.glob(os.path.join(HERE, 'static', '**', '*.html'), recursive=True) \
        + glob.glob(os.path.join(HERE, 'static', '**', '*.js'), recursive=True) \
        + glob.glob(os.path.join(HERE, 'templates', '**', '*.html'), recursive=True)
    for f in files:
        if '/vendor/' in f or '.min.' in f:
            continue
        src = open(f, encoding='utf-8', errors='ignore').read()
        # drop // line comments so commented-out calls don't count
        src = re.sub(r'(?m)^\s*//.*$', '', src)
        for m in _FETCH_LITERAL.finditer(src):
            url, concatenated = m.group(2), m.group(3)
            path = url.split('?')[0].split('#')[0]
            if concatenated or path.endswith('/') or '${' in path:
                continue  # built at runtime; can't check statically
            try:
                adapter.match(path, method='GET')
            except (RequestRedirect, MethodNotAllowed):
                pass
            except NotFound:
                missing.append(f'{os.path.relpath(f, HERE)}: {url}')
    assert not missing, 'Pages call API endpoints that do not exist:\n' + '\n'.join(sorted(set(missing)))


@pytest.fixture
def ctx():
    flask_app.config['TESTING'] = True
    with flask_app.app_context():
        db.create_all()
        yield


def _user(email):
    u = User.query.filter_by(email=email).first()
    if not u:
        u = User(email=email, password_hash='x', name='Kwargs Test')
        db.session.add(u)
        db.session.commit()
    return u


def test_inspector_impact_reads_report_analysis(ctx):
    from flywheel_notifications import get_inspector_impact_stats
    u = _user(f'kw-inspector-{uuid.uuid4().hex[:8]}@example.com')
    insp = Inspector(user_id=u.id)
    db.session.add(insp)
    db.session.commit()
    db.session.add_all([
        InspectorReport(inspector_id=insp.id, inspector_user_id=u.id, property_address='1 A St',
                        analysis_json=json.dumps({
                            'property_price': 800000,
                            'offer_strategy': {'recommended_offer': 770000},
                            'risk_score': {'deal_breakers': ['roof']},
                            'cross_reference': {'contradictions': ['a', 'b']}})),
        InspectorReport(inspector_id=insp.id, inspector_user_id=u.id, property_address='2 B St',
                        analysis_json=None),
    ])
    db.session.commit()
    stats = get_inspector_impact_stats(insp.id)
    assert stats == {'total_analyses': 1, 'total_savings': 30000, 'reports_this_month': 2}

    with flask_app.test_client() as c:
        with c.session_transaction() as s:
            s['_user_id'] = str(u.id)
            s['_fresh'] = True
        r = c.get('/api/inspector/impact')
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    rows = {row['property_address']: row for row in r.get_json()['reports']}
    assert rows['1 A St']['savings'] == 30000 and rows['1 A St']['findings_used'] == 3
    assert rows['2 B St']['analyses_run'] == 0


def test_post_close_survey_awards_and_records_credit(ctx):
    u = _user(f'kw-survey-{uuid.uuid4().hex[:8]}@example.com')
    u.analysis_credits = 2
    token = uuid.uuid4().hex
    db.session.add(PostCloseSurvey(token=token, user_id=u.id, status='sent', sent_at=datetime.utcnow()))
    db.session.commit()
    uid = u.id
    with flask_app.test_client() as c:
        r = c.post('/api/survey/post-close', json={'token': token, 'did_buy': 'walked_away'})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    db.session.expire_all()
    assert User.query.get(uid).analysis_credits == 3
    ct = CreditTransaction.query.filter_by(user_id=uid, plan_id='post_close_survey').one()
    assert ct.credits == 1 and ct.status == 'completed'
