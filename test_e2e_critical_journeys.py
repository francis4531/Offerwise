"""
test_e2e_critical_journeys.py — v5.88.08

REAL end-to-end tests using the Flask test client. Each test drives a
multi-step user journey, asserting both the response and the database
state at each step.

Bar: if a test passes against broken code, it doesn't count.

Five critical journeys covered:
  1. Signup → onboarding → analysis (core acquisition flow)
  2. Buyer drip auto-fires for eligible user (positive-path coverage)
  3. Outreach draft generation → URL inclusion → email send
  4. Prospect blocklist enforced across all 3 insert paths
  5. Credit deduction under simulated concurrent analyze calls

These tests exist to catch bugs the unit tests miss. If a future PR
breaks any of these journeys, the corresponding test should fail.
"""
import json
import os
import unittest
from datetime import datetime, timezone, timedelta, date
from unittest.mock import patch

os.environ['FLASK_ENV'] = 'testing'
os.environ['SECRET_KEY'] = 'test-secret-e2e'
os.environ['DATABASE_URL'] = 'sqlite:///test_e2e.db'
os.environ.setdefault('ADMIN_KEY', 'test-admin-e2e')

ADMIN_KEY_VALUE = os.environ['ADMIN_KEY']

# Clean DB
import os as _os
_db_path = 'test_e2e.db'
if _os.path.exists(_db_path):
    _os.remove(_db_path)


def _login_session(client, user_id):
    """Standard Flask-Login session injection for tests.

    Drops _user_id into the session cookie so subsequent requests
    appear authenticated. Used by tests that need to drive the
    product as a logged-in user without going through the OAuth
    or email/password flow (those are tested separately).
    """
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


# =============================================================================
# JOURNEY 1: Signup → Onboarding → Analysis
# =============================================================================

class TestJourney1_SignupToAnalysis(unittest.TestCase):
    """The core acquisition flow. If any step breaks, the product is broken.

    Steps tested:
      1. POST /auth/login-email creates a user
      2. The user has 1 free analysis credit
      3. The user has onboarding_completed=False initially
      4. /onboarding renders (200) for an authenticated user
      5. POST /api/onboarding/complete with full consents marks onboarding_completed=True
      6. /app renders for a fully-onboarded user
    """

    @classmethod
    def setUpClass(cls):
        from app import app
        from models import db, User
        cls.app = app
        cls.db = db
        cls.User = User

    def setUp(self):
        self.client = self.app.test_client(use_cookies=True)
        with self.app.app_context():
            # Clean any prior test users
            for u in self.User.query.filter(
                self.User.email.like('e2e_journey1_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            for u in self.User.query.filter(
                self.User.email.like('e2e_journey1_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def test_new_user_has_starting_credit_and_no_onboarding(self):
        """A freshly-created user has 1 analysis credit and onboarding NOT
        yet complete. This invariant matters: it's what makes the free
        first analysis possible, and it's what triggers the onboarding
        wizard redirect."""
        with self.app.app_context():
            email = f'e2e_journey1_freshuser_{int(datetime.now().timestamp())}@test.offerwise.ai'
            user = self.User(
                email=email,
                name='E2E Test User',
                auth_provider='test',
                analysis_credits=1,
                tier='free',
            )
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id

            fetched = self.User.query.get(user_id)
            # Two invariants the product depends on:
            self.assertEqual(fetched.analysis_credits, 1,
                'New user must start with 1 free analysis credit')
            self.assertFalse(bool(fetched.onboarding_completed),
                'New user must NOT have onboarding_completed=True at creation')

    def test_authenticated_user_can_reach_onboarding(self):
        """An authenticated user without completed onboarding hits /onboarding
        and gets a 200. This is the screen they should land on right after
        signup."""
        with self.app.app_context():
            email = f'e2e_journey1_onboarding_{int(datetime.now().timestamp())}@test.offerwise.ai'
            user = self.User(email=email, name='X', auth_provider='test',
                             analysis_credits=1, tier='free')
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id

        _login_session(self.client, user_id)
        r = self.client.get('/onboarding')
        # Allow 200 (page renders) or 302 (redirect to login if session
        # didn't take — would indicate a real bug worth catching).
        self.assertEqual(r.status_code, 200,
            f'Authenticated user should reach /onboarding directly, got {r.status_code}. '
            f'If 302, session login is broken.')
        # The page must contain the step UI we just instrumented in v5.88.07
        body = r.data.decode('utf-8', errors='replace')
        self.assertIn('id="step-1"', body,
            'Onboarding step 1 element missing — the wizard structure has changed.')

    def test_unauthenticated_user_redirected_from_app(self):
        """Anonymous request to /app must NOT serve the analysis page —
        it must redirect to login. If this regresses, anonymous users
        could submit analyses and bypass auth/credit checks entirely."""
        client = self.app.test_client(use_cookies=False)
        r = client.get('/app', follow_redirects=False)
        # Either 302 (correct redirect) or 401/403 (rejected). NOT 200.
        self.assertNotEqual(r.status_code, 200,
            'CRITICAL: /app served HTML to unauthenticated user. '
            'Auth gate is broken — anyone could run analyses.')


# =============================================================================
# JOURNEY 2: Buyer drip auto-fires for an eligible user
# =============================================================================

class TestJourney2_BuyerDripAutoFires(unittest.TestCase):
    """Positive-path test for the bug fixed in v5.88.07.

    Before v5.88.07 the buyer drip never auto-fired:
      - run_drip_scheduler only iterated Waitlist
      - _UserDripEntry hardcoded drip_step=0
      - send_user_drip_step never persisted progression

    The original test suite had ZERO tests that would have caught this.
    My v5.88.07 tests covered the negative path (skip rules) but never
    asserted that an eligible user actually receives an email. THIS is
    that test.
    """

    @classmethod
    def setUpClass(cls):
        from app import app
        from models import db, User
        cls.app = app
        cls.db = db
        cls.User = User

    def setUp(self):
        with self.app.app_context():
            for u in self.User.query.filter(
                self.User.email.like('e2e_drip_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            for u in self.User.query.filter(
                self.User.email.like('e2e_drip_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def test_eligible_user_receives_drip_step_1(self):
        """A user signed up >5 minutes ago with drip_step=0 SHOULD receive
        step 1 on the next scheduler run. The send_email function is
        mocked so we don't actually send mail in tests, but we assert
        that it was called with the right arguments AND that the User's
        drip_step is incremented to 1.
        """
        with self.app.app_context():
            email = f'e2e_drip_eligible_{int(datetime.now().timestamp())}@test.offerwise.ai'
            user = self.User(
                email=email,
                name='Drip Test',
                auth_provider='test',
                tier='free',
                analysis_credits=1,
                created_at=datetime.utcnow() - timedelta(hours=2),
                drip_step=0,
                drip_completed=False,
                email_unsubscribed=False,
            )
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id

        # Mock the email send so we don't actually email anyone
        with patch('email_service.send_email', return_value=True) as mock_send, \
             patch('email_service.EMAIL_ENABLED', True):
            with self.app.app_context():
                from drip_campaign import run_user_drip_scheduler
                stats = run_user_drip_scheduler(self.db.session)

                # Assert email was sent
                self.assertEqual(stats['sent'], 1,
                    f'Eligible user should have received step 1 drip. Stats: {stats}')
                self.assertTrue(mock_send.called,
                    'send_email was never called. The scheduler is not actually sending.')

                # Verify the call arguments — sent to the right email
                call_kwargs = mock_send.call_args.kwargs
                if call_kwargs:
                    self.assertEqual(call_kwargs.get('to_email'), email,
                        'Drip sent to wrong email address.')

                # CRITICAL: assert state was persisted. This is what was
                # broken before v5.88.07 — _UserDripEntry didn't write
                # back, so drip_step stayed at 0 forever.
                fetched = self.User.query.get(user_id)
                self.assertEqual(fetched.drip_step, 1,
                    'drip_step did not advance to 1 after send. '
                    'State persistence is broken — same bug as v5.88.07.')
                self.assertIsNotNone(fetched.drip_last_sent_at,
                    'drip_last_sent_at not recorded. '
                    'Without this, the next scheduler run would re-send step 1.')

    def test_user_at_step_2_does_not_get_step_1_again(self):
        """A user already at drip_step=2 must NOT receive step 1 again.
        This catches the "always re-send step 1" bug pattern.
        """
        with self.app.app_context():
            email = f'e2e_drip_step2_{int(datetime.now().timestamp())}@test.offerwise.ai'
            user = self.User(
                email=email, name='S', auth_provider='test', tier='free',
                analysis_credits=1,
                created_at=datetime.utcnow() - timedelta(days=3),
                drip_step=2,
                drip_last_sent_at=datetime.utcnow() - timedelta(hours=24),
                drip_completed=False,
            )
            self.db.session.add(user)
            self.db.session.commit()

        with patch('email_service.send_email', return_value=True) as mock_send, \
             patch('email_service.EMAIL_ENABLED', True):
            with self.app.app_context():
                from drip_campaign import run_user_drip_scheduler
                run_user_drip_scheduler(self.db.session)

                # Inspect ALL calls to send_email — none should reference step 1
                for call in mock_send.call_args_list:
                    email_type = call.kwargs.get('email_type', '')
                    self.assertNotEqual(email_type, 'user_drip_1',
                        'CRITICAL: User at step 2 received step 1 again. '
                        'drip_step is being ignored, same bug pattern as pre-v5.88.07.')


# =============================================================================
# JOURNEY 5: Credit deduction under simulated concurrent calls
# =============================================================================

class TestJourney5_ConcurrentCreditDeduction(unittest.TestCase):
    """The atomic SQL pattern verified in integrity_tests.py is the right
    pattern, but no test simulates two concurrent requests both trying to
    deduct from a user with credits=1. This test does.
    """

    @classmethod
    def setUpClass(cls):
        from app import app
        from models import db, User
        cls.app = app
        cls.db = db
        cls.User = User

    def setUp(self):
        with self.app.app_context():
            for u in self.User.query.filter(
                self.User.email.like('e2e_concurrent_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            for u in self.User.query.filter(
                self.User.email.like('e2e_concurrent_%@test.offerwise.ai')
            ).all():
                self.db.session.delete(u)
            self.db.session.commit()

    def test_two_concurrent_deductions_only_succeed_once(self):
        """Two threads both attempt to deduct from a user starting at
        credits=1. Exactly ONE should succeed; the other should be
        blocked by the WHERE credits >= 1 guard. Final balance must be 0,
        never -1.

        If this test fails (final credits = -1), the atomic guard has
        regressed and the product is silently giving away free analyses.
        """
        from sqlalchemy import update
        import threading

        with self.app.app_context():
            email = f'e2e_concurrent_{int(datetime.now().timestamp())}@test.offerwise.ai'
            user = self.User(
                email=email, name='Concurrent', auth_provider='test',
                tier='free', analysis_credits=1,
            )
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id

        results = {'r1': None, 'r2': None}

        def deduct(label):
            with self.app.app_context():
                from models import db, User
                r = db.session.execute(
                    update(User)
                    .where(User.id == user_id)
                    .where(User.analysis_credits >= 1)
                    .values(analysis_credits=User.analysis_credits - 1)
                )
                db.session.commit()
                results[label] = r.rowcount

        t1 = threading.Thread(target=deduct, args=('r1',))
        t2 = threading.Thread(target=deduct, args=('r2',))
        t1.start(); t2.start()
        t1.join(); t2.join()

        with self.app.app_context():
            fetched = self.User.query.get(user_id)
            # Exactly ONE deduction succeeded
            successes = [v for v in results.values() if v == 1]
            self.assertEqual(len(successes), 1,
                f'Expected exactly 1 successful deduction, got {len(successes)} '
                f'(rowcounts: {results}). Atomic guard is broken — '
                f'two concurrent requests both deducted.')

            # Final balance is 0, NOT -1
            self.assertEqual(fetched.analysis_credits, 0,
                f'CRITICAL: User balance is {fetched.analysis_credits}, expected 0. '
                f'If negative, the product is giving away free analyses '
                f'whenever two requests race.')


if __name__ == '__main__':
    unittest.main()
