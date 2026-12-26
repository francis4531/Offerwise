"""
v5.89.356 data-layer jobs: RentCast cache and budget, bounce suppression,
watch expiry, retention, referral credit timing, trainer isolation, and the
removed debug route.

Runs on the shared SQLite test database (conftest sets DATABASE_URL).
"""
import base64
import hashlib
import hmac
import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock


def _fresh_app():
    from app import app, db
    with app.app_context():
        db.create_all()
    return app, db


def _user(db, **kw):
    from models import User
    u = User(email=kw.pop('email', f'w4-{uuid.uuid4().hex[:8]}@example.com'),
             name=kw.pop('name', 'W4'), tier=kw.pop('tier', 'free'))
    if hasattr(u, 'set_password'):
        try:
            u.set_password('Passw0rd!xyz')
        except Exception:
            pass
    for k, v in kw.items():
        setattr(u, k, v)
    db.session.add(u)
    db.session.commit()
    return u


class TestRentCastCache(unittest.TestCase):
    """Every RentCast call goes through rentcast_cache: repeated lookups do
    not spend quota, and the monthly cap turns live calls into a 429."""

    def setUp(self):
        self.app, self.db = _fresh_app()
        import rentcast_cache as rc
        rc._MEM.clear()
        self.rc = rc

    def _resp(self, status=200, payload=None):
        m = MagicMock()
        m.status_code = status
        m.json.return_value = payload if payload is not None else {'price': 500000}
        m.text = json.dumps(m.json.return_value)
        return m

    def test_second_call_is_served_from_cache(self):
        with self.app.app_context():
            with patch('rentcast_cache.requests.get', return_value=self._resp()) as g:
                a = self.rc.rentcast_get('avm/value', {'address': '1 Main St, Frisco, TX 75034'}, api_key='k')
                b = self.rc.rentcast_get('avm/value', {'address': '1 main st, frisco, tx 75034'}, api_key='k')
            self.assertEqual(g.call_count, 1, 'address case/whitespace must normalise to one cache key')
            self.assertFalse(a.from_cache)
            self.assertTrue(b.from_cache)
            self.assertEqual(b.json()['price'], 500000)

    def test_404_is_cached_too(self):
        with self.app.app_context():
            with patch('rentcast_cache.requests.get', return_value=self._resp(404, {})) as g:
                self.rc.rentcast_get('avm/value', {'address': '9 Nowhere Rd'}, api_key='k')
                r = self.rc.rentcast_get('avm/value', {'address': '9 Nowhere Rd'}, api_key='k')
            self.assertEqual(g.call_count, 1)
            self.assertEqual(r.status_code, 404)

    def test_monthly_cap_blocks_live_calls(self):
        from models import ExternalApiCache
        with self.app.app_context():
            ExternalApiCache.query.delete()
            self.db.session.commit()
            with patch.dict(os.environ, {'RENTCAST_MONTHLY_CAP': '2'}):
                with patch('rentcast_cache.requests.get', return_value=self._resp()) as g:
                    for i in range(2):
                        self.rc.rentcast_get('avm/value', {'address': f'{i} Cap St'}, api_key='k')
                    blocked = self.rc.rentcast_get('avm/value', {'address': '99 Cap St'}, api_key='k')
                self.assertEqual(g.call_count, 2)
                self.assertEqual(blocked.status_code, 429)
                self.assertEqual(self.rc.monthly_live_calls(), 2)

    def test_no_raw_requests_to_rentcast_outside_the_cache_module(self):
        """Grep guard: nobody calls api.rentcast.io directly any more."""
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        offenders = []
        for fn in os.listdir(here):
            if not fn.endswith('.py') or fn.startswith('test_') or fn == 'rentcast_cache.py':
                continue
            src = open(os.path.join(here, fn), encoding='utf-8', errors='ignore').read()
            if re.search(r"requests\.get\([^)]*(RENTCAST_BASE|rentcast\.io)", src):
                offenders.append(fn)
        self.assertEqual(offenders, [], f'direct RentCast calls bypass the cache/budget: {offenders}')


class TestBounceSuppression(unittest.TestCase):
    """A Resend bounce or complaint suppresses the address for every future
    send, transactional or not."""

    KEY = b'supersecretwebhookkey1234567890abc'

    def _sign(self, body, msg_id, ts):
        signed = f'{msg_id}.{ts}.{body.decode("utf-8")}'
        return 'v1,' + base64.b64encode(hmac.new(self.KEY, signed.encode(), hashlib.sha256).digest()).decode()

    def test_bounce_writes_unsubscribe_and_flags_user(self):
        try:
            import svix  # noqa: F401
        except ImportError:
            self.skipTest('svix not installed')
        app, db = _fresh_app()
        from models import OutreachUnsubscribe, User
        with app.app_context():
            u = _user(db)
            email = u.email
            secret = 'whsec_' + base64.b64encode(self.KEY).decode()
            body = json.dumps({'type': 'email.bounced',
                               'data': {'email_id': 'em_1', 'to': [email]}}).encode()
            ts = str(int(time.time()))
            headers = {'svix-id': 'msg_b1', 'svix-timestamp': ts,
                       'svix-signature': self._sign(body, 'msg_b1', ts),
                       'Content-Type': 'application/json'}
            with patch.dict(os.environ, {'RESEND_WEBHOOK_SECRET': secret}):
                r = app.test_client().post('/webhook/resend', data=body, headers=headers)
                self.assertEqual(r.status_code, 200, r.data)
                # second delivery of the same bounce must not violate the unique email
                r2 = app.test_client().post('/webhook/resend', data=body, headers=headers)
                self.assertEqual(r2.status_code, 200)
            db.session.expire_all()
            self.assertIsNotNone(OutreachUnsubscribe.query.filter_by(email=email.lower()).first())
            self.assertTrue(User.query.get(u.id).email_unsubscribed)
            from email_service import is_email_suppressed
            self.assertTrue(is_email_suppressed(email))


class TestWatchExpiryAndRetention(unittest.TestCase):

    def setUp(self):
        self.app, self.db = _fresh_app()

    def test_expired_watches_are_deactivated(self):
        from models import PropertyWatch
        import data_retention as dr
        with self.app.app_context():
            u = _user(self.db)
            now = datetime.utcnow()
            live = PropertyWatch(user_id=u.id, address='1 Live St', is_active=True,
                                 expires_at=now + timedelta(days=10))
            dead = PropertyWatch(user_id=u.id, address='2 Dead St', is_active=True,
                                 expires_at=now - timedelta(days=1))
            self.db.session.add_all([live, dead])
            self.db.session.commit()
            n = dr.expire_property_watches(now=now)
            self.assertGreaterEqual(n, 1)
            self.db.session.expire_all()
            self.assertTrue(PropertyWatch.query.get(live.id).is_active)
            self.assertFalse(PropertyWatch.query.get(dead.id).is_active)

    def test_retention_removes_only_stale_rows(self):
        from models import MagicLink, GTMFunnelEvent, EmailEvent, ExternalApiCache
        import data_retention as dr
        with self.app.app_context():
            now = datetime.utcnow()
            old = now - timedelta(days=120)
            u = _user(self.db)
            self.db.session.add_all([
                MagicLink(email=u.email, token=uuid.uuid4().hex, expires_at=old),
                MagicLink(email=u.email, token=uuid.uuid4().hex, expires_at=now + timedelta(minutes=10)),
                GTMFunnelEvent(session_id='s-old', stage='landing', created_at=old),
                GTMFunnelEvent(session_id='s-new', stage='landing', created_at=now),
                EmailEvent(resend_id='r-old', to_email='a@b.c', event_type='delivered', ts=old),
                EmailEvent(resend_id='r-new', to_email='a@b.c', event_type='delivered', ts=now),
                ExternalApiCache(provider='rentcast', endpoint='avm/value', cache_key='k-old',
                                 status_code=200, payload_json='{}', live_call=True, fetched_at=old),
            ])
            self.db.session.commit()
            counts = dr.run_retention(now=now)
            self.assertGreaterEqual(counts['magic_links'], 1)
            self.assertGreaterEqual(counts['gtm_funnel_events'], 1)
            self.assertGreaterEqual(counts['email_events'], 1)
            self.assertGreaterEqual(counts['external_api_cache'], 1)
            self.assertIsNotNone(GTMFunnelEvent.query.filter_by(session_id='s-new').first())
            self.assertIsNone(GTMFunnelEvent.query.filter_by(session_id='s-old').first())
            self.assertIsNotNone(EmailEvent.query.filter_by(resend_id='r-new').first())
            self.assertEqual(MagicLink.query.filter(MagicLink.expires_at < old + timedelta(seconds=1)).count(), 0)

    def test_crawled_archives_keep_newest_seven(self):
        import tempfile
        import data_retention as dr
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, 'permits')
            for d in range(10):
                os.makedirs(os.path.join(src, f'2026-01-{d + 1:02d}'))
            removed = dr.prune_crawled_archives(keep=7, base=tmp)
            self.assertEqual(removed, 3)
            left = sorted(os.listdir(src))
            self.assertEqual(left[0], '2026-01-04')
            self.assertEqual(len(left), 7)


class TestReferralCreditTiming(unittest.TestCase):
    """Referrer credits are earned on the referee's first completed analysis,
    not at signup, and only once."""

    def setUp(self):
        self.app, self.db = _fresh_app()

    def test_signup_gives_referee_bonus_only(self):
        from referral_service import ReferralService
        from models import Referral
        with self.app.app_context():
            referrer = _user(self.db, analysis_credits=0, total_referrals=0, referral_credits_earned=0)
            referrer.referral_code = 'REF' + uuid.uuid4().hex[:6].upper()
            self.db.session.commit()
            referee = _user(self.db, analysis_credits=1)
            out = ReferralService.process_signup_referral(referee, referrer.referral_code)
            self.assertTrue(out.get('success'), out)
            self.db.session.expire_all()
            self.assertEqual(referrer.analysis_credits, 0, 'referrer must not be paid at signup')
            self.assertEqual(referee.analysis_credits, 2)
            ref = Referral.query.filter_by(referee_id=referee.id).first()
            self.assertFalse(ref.credits_awarded)

            granted = ReferralService.award_on_first_analysis(referee)
            self.db.session.commit()
            self.assertEqual(granted, ReferralService.REFERRER_CREDITS_ON_FIRST_ANALYSIS)
            self.db.session.expire_all()
            self.assertEqual(referrer.analysis_credits, ReferralService.REFERRER_CREDITS_ON_FIRST_ANALYSIS)
            self.assertEqual(referrer.total_referrals, 1)
            self.assertTrue(Referral.query.get(ref.id).credits_awarded)
            self.assertIsNotNone(Referral.query.get(ref.id).first_analysis_date)
            # idempotent
            self.assertEqual(ReferralService.award_on_first_analysis(referee), 0)
            self.db.session.commit()
            self.db.session.expire_all()
            self.assertEqual(referrer.analysis_credits, ReferralService.REFERRER_CREDITS_ON_FIRST_ANALYSIS)

    def test_analysis_route_calls_the_award(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'analysis_routes.py'),
                   encoding='utf-8').read()
        self.assertIn('award_on_first_analysis(current_user)', src)


class TestTrainerIsolationAndRouteRemoval(unittest.TestCase):

    def test_cron_trainer_uses_subprocess_launcher(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app.py'), encoding='utf-8').read()
        self.assertIn('start_training_subprocess()', src)
        self.assertNotIn("from admin_routes import _execute_training\n                    job = {'log': []", src)

    def test_launcher_and_waiter_exist(self):
        import admin_routes
        self.assertTrue(callable(admin_routes.start_training_subprocess))
        self.assertTrue(callable(admin_routes.wait_for_training_job))
        state = admin_routes.wait_for_training_job('does-not-exist', timeout_seconds=0, poll_seconds=0)
        self.assertNotEqual(state.get('status'), 'running')

    def test_relabel_writes_v2_columns_only(self):
        import relabel_pipeline as rp
        src = open(rp.__file__, encoding='utf-8').read()
        self.assertIn("update_kwargs['category_v2'] = cat_pred_str", src)
        self.assertNotIn("update_kwargs['category'] = cat_pred_str", src)
        self.assertIn('RELABEL_SOURCE_VERSION', src)

    def test_cost_predictor_no_longer_trains_on_its_own_output(self):
        import ml_training_pipeline as mtp
        src = open(mtp.__file__, encoding='utf-8').read()
        self.assertNotIn("for a in Analysis.query.filter(Analysis.status == 'completed'", src)
        self.assertNotIn("national average", src)
        self.assertIn('ContractorJobCompletion', src)
        self.assertIn('PostCloseSurvey', src)

    def test_market_test_debug_route_is_gone(self):
        from app import app
        rules = {r.rule for r in app.url_map.iter_rules()}
        self.assertNotIn('/api/debug/market-test', rules)
        self.assertIn('/api/debug/delete-all-my-data', rules)

    def test_scheduler_is_off_under_testing(self):
        import app as appmod
        self.assertTrue(getattr(appmod, '_scheduler_off', False))
        self.assertEqual(os.environ.get('FLASK_ENV'), 'testing')


if __name__ == '__main__':
    unittest.main()
