"""test_outreach_removed.py — v5.89.353

Francis: the Hunter.io integration never worked and the founder/B2B outreach
subsystem is retired. These tests keep it from creeping back: no provider
modules, no outreach routes, no scheduled jobs, no admin view. The legacy
tables stay in the database and /unsubscribe still honors links in emails
that were already sent.
"""
import glob
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

REMOVED_MODULES = ('hunter_service', 'apollo_service', 'snov_service', 'verifier_service',
                   'prospect_research_service', 'outreach_campaign_service', 'discovery_crawler',
                   'seniority_filter', 'b2b_followup', 'buyer_research_service')


class TestOutreachRemoved(unittest.TestCase):
    def test_modules_are_gone(self):
        for m in REMOVED_MODULES:
            self.assertFalse(os.path.exists(os.path.join(HERE, m + '.py')), m)
            with self.assertRaises(ImportError, msg=m):
                __import__(m)

    def test_no_live_import_of_removed_modules(self):
        pat = re.compile(r"^\s*(from|import)\s+(%s)\b" % '|'.join(REMOVED_MODULES), re.M)
        hits = []
        for fn in glob.glob(os.path.join(HERE, '*.py')) + glob.glob(os.path.join(HERE, 'scripts', '*.py')):
            if os.path.basename(fn) == os.path.basename(__file__):
                continue
            src = open(fn, encoding='utf-8', errors='ignore').read()
            for m in pat.finditer(src):
                hits.append(f"{os.path.relpath(fn, HERE)}: {m.group(0).strip()}")
        self.assertEqual(hits, [], '\n'.join(hits))

    def test_no_outreach_or_provider_routes(self):
        from app import app
        bad = [str(r) for r in app.url_map.iter_rules()
               if re.search(r"/api/admin/(outreach|hunter|apollo|snov|verifier|discover|discovery)\b|/api/cron/b2b-followup", str(r))]
        self.assertEqual(bad, [], bad)

    def test_unsubscribe_still_registered(self):
        from app import app
        self.assertIn('/unsubscribe', [str(r) for r in app.url_map.iter_rules()])

    def test_unsubscribe_token_roundtrip(self):
        import hashlib, hmac, os as _os
        from unsubscribe_route import verify_unsubscribe_token
        secret = _os.environ.get('OUTREACH_UNSUB_SECRET') or _os.environ.get('SECRET_KEY', 'fallback-key')
        tok = hmac.new(secret.encode(), b'a@b.com:0', hashlib.sha256).hexdigest()[:32]
        self.assertTrue(verify_unsubscribe_token('A@b.com', 0, tok))
        self.assertFalse(verify_unsubscribe_token('a@b.com', 0, 'x' * 32))

    def test_no_scheduled_outreach_jobs(self):
        src = open(os.path.join(HERE, 'app.py'), encoding='utf-8').read()
        for job_id in ("id='b2b_followup'", "id='discovery_crawler'"):
            self.assertNotIn(job_id, src)

    def test_admin_has_no_outreach_view(self):
        src = open(os.path.join(HERE, 'static', 'admin.html'), encoding='utf-8').read()
        self.assertNotIn('id="view-outreach"', src)
        self.assertNotIn('data-view="outreach"', src)
        self.assertNotIn('/api/admin/outreach/', src)
        self.assertNotIn('/api/admin/hunter/', src)


if __name__ == '__main__':
    unittest.main()
