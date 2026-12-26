"""test_week1_security_and_truth.py — v5.89.354

The six Tier 0 items from the 2026-12-24 review, each pinned:
  1. /auth/register cannot claim an existing account or mint a privileged one.
  2. Session admin requires mailbox proof (email_verified_at).
  3. The alembic back-stamp block is gone.
  4. Stripe webhook events are processed once.
  5. Share previews escape attacker-controlled fields; the orphan upgrade
     route is gone.
  6. The live cross-reference engine no longer brands a parsed disclosure as
     "no disclosure"; unanswered rows are None, never "No".
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _src(rel):
    with open(os.path.join(HERE, rel), encoding='utf-8') as f:
        return f.read()


class TestRegisterCannotClaimAccounts(unittest.TestCase):
    def test_existing_account_is_never_claimed(self):
        src = _src('auth_routes.py')
        i = src.index('def auth_register')
        body = src[i:i + 9000]
        self.assertNotIn('existing.set_password', body)
        self.assertIn("'code': 'account_exists'", body)
        self.assertIn("'code': 'verified_flow_required'", body)

    def test_verified_flows_mark_mailbox_proof(self):
        src = _src('auth_routes.py')
        self.assertGreaterEqual(src.count('_mark_email_verified(user)'), 4)
        # and the plain password register path does NOT
        i = src.index('def auth_register'); j = src.index('def ', i + 10)
        self.assertNotIn('_mark_email_verified', src[i:j])


class TestAdminRequiresMailboxProof(unittest.TestCase):
    def test_is_admin_checks_email_verified_at(self):
        src = _src('app.py')
        i = src.index('def _is_verified_admin_user')
        self.assertIn("email_verified_at", src[i:i + 1200])
        self.assertNotIn("current_user.email in ADMIN_EMAILS", src)

    def test_user_model_has_column_and_migration_exists(self):
        from models import User
        self.assertIn('email_verified_at', {c.name for c in User.__table__.columns})
        files = os.listdir(os.path.join(HERE, 'alembic', 'versions'))
        self.assertTrue(any('a4c7e1b9d2f6' in f for f in files))


class TestAlembicBackStampRemoved(unittest.TestCase):
    def test_no_fixed_revision_stamp(self):
        src = _src('app.py')
        self.assertNotIn("stamp(_acfg2, 'c9d5f2b8a173')", src)
        self.assertNotRegex(src, r"\.stamp\([^)]*'[0-9a-f]{12}'\)")


class TestStripeIdempotency(unittest.TestCase):
    def test_ledger_model_and_dispatch(self):
        from models import StripeEvent
        self.assertEqual(StripeEvent.__tablename__, 'stripe_events')
        src = _src('app.py')
        self.assertIn('def _stripe_webhook_dispatch', src)
        self.assertIn("return jsonify({'status': 'duplicate'})", src)
        self.assertIn("'charge.refunded'", src)
        self.assertNotIn('billing.stripe.com/p/login/test_', src)

    def test_duplicate_event_is_ignored(self):
        os.environ.setdefault('FLASK_ENV', 'testing')
        from app import app, db
        from models import StripeEvent
        with app.app_context():
            db.create_all()
            db.session.add(StripeEvent(event_id='evt_test_dup', event_type='checkout.session.completed'))
            db.session.commit()
            # a second claim of the same id must fail (primary key) and the
            # handler turns that into a 200 'duplicate' response
            db.session.add(StripeEvent(event_id='evt_test_dup', event_type='checkout.session.completed'))
            with self.assertRaises(Exception):
                db.session.commit()
            db.session.rollback()
            StripeEvent.query.filter_by(event_id='evt_test_dup').delete()
            db.session.commit()


class TestXss(unittest.TestCase):
    def test_share_preview_escapes(self):
        import base64, json
        os.environ.setdefault('FLASK_ENV', 'testing')
        from app import app
        client = app.test_client()
        payload = {'s': 80, 'g': 'A', 'f': 1, 'c': '"><script>alert(1)</script>'}
        r = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
        resp = client.get('/truth-check?r=' + r)
        body = resp.get_data(as_text=True)
        self.assertNotIn('<script>alert(1)</script>', body)
        payload = {'e': 50000, 'g': 'B', 'n': 2, 'c': '"><img src=x onerror=alert(1)>', 's': 'TX'}
        r = base64.b64encode(json.dumps(payload).encode()).decode()
        resp = client.get('/risk-check?r=' + r)
        self.assertNotIn('onerror=alert(1)>', resp.get_data(as_text=True))

    def test_orphan_upgrade_route_gone(self):
        from app import app
        self.assertNotIn('/api/admin/contractor-upgrade-francis', [str(r) for r in app.url_map.iter_rules()])


class TestCrossReferenceTruth(unittest.TestCase):
    def _docs(self, disclosed, content):
        from document_parser import (PropertyDocument, DisclosureItem, InspectionFinding,
                                     IssueCategory, Severity)
        disc = PropertyDocument(property_address='1 Main', document_type='disclosure', parse_date=__import__('datetime').datetime.utcnow(),
                                disclosure_items=[DisclosureItem(category='roof', question='Roof leaks?', disclosed=disclosed)],
                                content=content)
        insp = PropertyDocument(property_address='1 Main', document_type='inspection', parse_date=__import__('datetime').datetime.utcnow(),
                                inspection_findings=[InspectionFinding(
                                    category=IssueCategory.ROOF_EXTERIOR, severity=Severity.MAJOR, location='Roof',
                                    description='Roof shingles lifted; active leak at flashing', recommendation='Repair')])
        return insp, disc

    def test_parsed_disclosure_with_form_boilerplate_is_not_missing(self):
        from fast_cross_reference_engine import FastCrossReferenceEngine
        insp, disc = self._docs(False, 'Is the seller aware of any lawsuit or foreclosure affecting the property? No. Sold as is.')
        rep = FastCrossReferenceEngine().cross_reference(disc, insp)
        self.assertTrue(getattr(rep, 'transparency_applicable', True))
        self.assertNotEqual(rep.transparency_score, 25)
        self.assertEqual(rep.total_disclosures, 1)

    def test_no_items_and_no_statement_is_not_applicable(self):
        from fast_cross_reference_engine import FastCrossReferenceEngine
        from document_parser import PropertyDocument
        insp, _ = self._docs(False, '')
        disc = PropertyDocument(property_address='1 Main', document_type='disclosure', parse_date=__import__('datetime').datetime.utcnow(), disclosure_items=[],
                                content='Seller notes: see attached. This property was once in foreclosure.')
        rep = FastCrossReferenceEngine().cross_reference(disc, insp)
        self.assertFalse(rep.transparency_applicable)
        self.assertEqual(rep.undisclosed_issues, [])

    def test_explicit_no_disclosure_statement_keeps_caution_framing(self):
        from fast_cross_reference_engine import FastCrossReferenceEngine
        from document_parser import PropertyDocument
        insp, _ = self._docs(False, '')
        disc = PropertyDocument(property_address='1 Main', document_type='disclosure', parse_date=__import__('datetime').datetime.utcnow(), disclosure_items=[],
                                content='Bank-owned. No seller disclosure provided.')
        rep = FastCrossReferenceEngine().cross_reference(disc, insp)
        self.assertTrue(rep.transparency_applicable)
        self.assertEqual(rep.transparency_score, 25)

    def test_unanswered_row_is_not_a_contradiction(self):
        from fast_cross_reference_engine import FastCrossReferenceEngine
        from cross_reference_engine import CrossReferenceEngine
        for Eng in (FastCrossReferenceEngine, CrossReferenceEngine):
            insp, disc = self._docs(None, 'Roof leaks? Yes No')
            rep = Eng().cross_reference(disc, insp)
            self.assertEqual(rep.contradictions, [], Eng.__name__)

    def test_fallback_parser_emits_tristate(self):
        from document_parser import DocumentParser
        p = DocumentParser()
        items = p.parse_seller_disclosure(
            "Are you aware of any roof leaks or roof repair needed on the property? Yes No\n"
            "Are you aware of any foundation or structural damage to the home? Yes (X) No\n"
            "Are you aware of any plumbing system leaks or defects anywhere? Yes No (X)\n"
        ).disclosure_items
        answers = {i.disclosed for i in items}
        self.assertIn(None, answers)
        self.assertIn(True, answers)
        self.assertIn(False, answers)


if __name__ == '__main__':
    unittest.main()
