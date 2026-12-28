"""test_model_attribute_refs.py — v5.89.362

Endpoints that referred to a model column the model does not have. Each one
raised AttributeError on every call and returned 500:

  * /api/dashboard/init treated User.get_current_usage() (a UsageRecord row)
    as a dict; every dashboard load fell back to the slow sequential path.
  * /api/gtm/threads ordered by GTMScannedThread.created_at (it is scanned_at).
  * /api/admin/signup-attribution filtered on User.first_signup_date (that is
    an EmailRegistry column; User has created_at).
  * /api/turk/cleanup-stale filtered on TurkSession.updated_at (never existed).

test_no_missing_model_attributes scans every non-test module for
`ModelClass.attr` and fails on any attribute the model lacks, so this class of
bug is caught before it ships.
"""
import ast
import glob
import os
from datetime import datetime, timedelta

import pytest

from app import app as flask_app
from models import db, User, TurkSession

HERE = os.path.dirname(os.path.abspath(__file__))
_ADMIN_KEY = 'test-admin-key-model-attrs'
_SKIP_DIRS = ('venv', '.venv', 'alembic', 'node_modules', 'tests')


def _source_files():
    for f in glob.glob(os.path.join(HERE, '**', '*.py'), recursive=True):
        rel = os.path.relpath(f, HERE)
        if rel.startswith(_SKIP_DIRS) or os.path.basename(rel).startswith('test_') \
                or 'site-packages' in rel or rel == 'conftest.py':
            continue
        yield rel, f


def test_no_missing_model_attributes():
    models = {}
    for m in db.Model.registry.mappers:
        models[m.class_.__name__] = m.class_
    missing = []
    with flask_app.app_context():
        for rel, path in _source_files():
            try:
                tree = ast.parse(open(path, encoding='utf-8').read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                        and node.value.id in models
                        and not hasattr(models[node.value.id], node.attr)):
                    missing.append(f'{rel}:{node.lineno}: {node.value.id}.{node.attr}')
    assert not missing, 'References to attributes the model does not have:\n' + '\n'.join(missing)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('ADMIN_KEY', _ADMIN_KEY)
    flask_app.config['TESTING'] = True
    with flask_app.app_context():
        db.create_all()
    with flask_app.test_client() as c:
        yield c


def _login(client, email='model-attrs@example.com', credits=4):
    with flask_app.app_context():
        u = User.query.filter_by(email=email).first()
        if not u:
            u = User(email=email, password_hash='x', name='Model Attrs')
            db.session.add(u)
        u.analysis_credits = credits
        db.session.commit()
        uid = u.id
    with client.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return uid


def test_dashboard_init_returns_credits(client):
    _login(client, credits=4)
    r = client.get('/api/dashboard/init')
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    credits = r.get_json()['credits']
    assert credits['remaining'] == 4
    assert credits['total'] == credits['used'] + credits['remaining']


def test_turk_cleanup_removes_only_stale_incomplete(client):
    old = datetime.utcnow() - timedelta(hours=30)
    with flask_app.app_context():
        TurkSession.query.filter(TurkSession.session_token.like('mattr-%')).delete(
            synchronize_session=False)
        db.session.add_all([
            TurkSession(session_token='mattr-stale', started_at=old, is_complete=False),
            TurkSession(session_token='mattr-done', started_at=old, is_complete=True),
            TurkSession(session_token='mattr-fresh', started_at=datetime.utcnow(), is_complete=False),
        ])
        db.session.commit()
    r = client.post('/api/turk/cleanup-stale', headers={'X-Admin-Key': _ADMIN_KEY})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()['removed'] >= 1
    with flask_app.app_context():
        left = {t.session_token for t in TurkSession.query.filter(
            TurkSession.session_token.like('mattr-%'))}
    assert left == {'mattr-done', 'mattr-fresh'}


@pytest.mark.parametrize('path', ['/api/gtm/threads', '/api/admin/signup-attribution'])
def test_admin_reports_no_longer_500(client, path):
    r = client.get(path, headers={'X-Admin-Key': _ADMIN_KEY})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]


def test_bad_ids_are_client_errors(client):
    _login(client)
    assert client.delete('/api/analyses/by-timestamp/not-a-number').status_code == 400
    for p in ('/api/docrepo/test/no-such-doc', '/api/docrepo/anonymize/no-such-doc'):
        assert client.get(p, headers={'X-Admin-Key': _ADMIN_KEY}).status_code == 404
