"""test_dmarc_report.py — v5.89.351

DMARC aggregate report parser (dmarc_report.py), its CLI wrapper
(scripts/dmarc_check.py) and POST /api/admin/dmarc-report.
"""
import gzip
import io
import os
import subprocess
import sys
import unittest
import zipfile
from datetime import datetime

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'test-secret-dmarc')
os.environ.setdefault('ADMIN_KEY', 'test-admin-key-dmarc')

from dmarc_report import DmarcReportError, format_summary, parse_report  # noqa: E402

# Shape of the real Google report for 2026-10-31 (one Resend send, all passing).
CLEAN = b"""<?xml version="1.0" encoding="UTF-8" ?>
<feedback>
  <version>1.0</version>
  <report_metadata>
    <org_name>google.com</org_name>
    <report_id>13474091291213986063</report_id>
    <date_range><begin>1793404800</begin><end>1793491199</end></date_range>
  </report_metadata>
  <policy_published>
    <domain>getofferwise.ai</domain><adkim>r</adkim><aspf>r</aspf>
    <p>quarantine</p><sp>quarantine</sp><pct>100</pct>
  </policy_published>
  <record>
    <row>
      <source_ip>54.240.11.31</source_ip><count>1</count>
      <policy_evaluated><disposition>none</disposition><dkim>pass</dkim><spf>pass</spf></policy_evaluated>
    </row>
    <identifiers><header_from>getofferwise.ai</header_from></identifiers>
    <auth_results>
      <dkim><domain>getofferwise.ai</domain><result>pass</result><selector>resend</selector></dkim>
      <dkim><domain>amazonses.com</domain><result>pass</result><selector>x</selector></dkim>
      <spf><domain>send.getofferwise.ai</domain><result>pass</result></spf>
    </auth_results>
  </record>
</feedback>"""

SPOOFED_ROW = b"""
  <record>
    <row>
      <source_ip>203.0.113.9</source_ip><count>7</count>
      <policy_evaluated><disposition>quarantine</disposition><dkim>fail</dkim><spf>fail</spf></policy_evaluated>
    </row>
    <identifiers><header_from>getofferwise.ai</header_from></identifiers>
    <auth_results><spf><domain>evil.example</domain><result>pass</result></spf></auth_results>
  </record>
"""

UNKNOWN_SIGNER_ROW = b"""
  <record>
    <row>
      <source_ip>198.51.100.4</source_ip><count>2</count>
      <policy_evaluated><disposition>none</disposition><dkim>pass</dkim><spf>fail</spf></policy_evaluated>
    </row>
    <identifiers><header_from>getofferwise.ai</header_from></identifiers>
    <auth_results>
      <dkim><domain>getofferwise.ai</domain><result>pass</result><selector>s1</selector></dkim>
      <dkim><domain>mailvendor.example</domain><result>pass</result><selector>s2</selector></dkim>
    </auth_results>
  </record>
"""


def _with(*rows):
    return CLEAN.replace(b'</feedback>', b''.join(rows) + b'</feedback>')


def _zip(xml, name='google.com!getofferwise.ai!1793404800!1793491199.xml'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr(name, xml)
    return buf.getvalue()


class TestParse(unittest.TestCase):
    def test_clean_report_has_no_flags(self):
        s = parse_report(CLEAN)
        self.assertTrue(s['ok'])
        self.assertEqual(s['flags'], [])
        self.assertEqual(s['reporter'], 'google.com')
        self.assertEqual(s['domain'], 'getofferwise.ai')
        self.assertEqual(s['policy'], 'quarantine')
        self.assertEqual(s['begin'], '2026-10-31 00:00 UTC')
        self.assertEqual(s['total_messages'], 1)
        self.assertEqual(s['dmarc_pass_messages'], 1)
        self.assertEqual(s['rows'][0]['source_ip'], '54.240.11.31')
        self.assertEqual(s['rows'][0]['dmarc'], 'pass')

    def test_zip_and_gzip_inputs(self):
        self.assertTrue(parse_report(_zip(CLEAN))['ok'])
        self.assertTrue(parse_report(gzip.compress(CLEAN))['ok'])

    def test_dmarc_failure_and_quarantine_are_flagged(self):
        s = parse_report(_with(SPOOFED_ROW))
        self.assertFalse(s['ok'])
        self.assertEqual(s['dmarc_fail_messages'], 7)
        reasons = [f['reason'] for f in s['flags'] if f['source_ip'] == '203.0.113.9']
        self.assertTrue(any('DMARC failed' in r for r in reasons))
        self.assertTrue(any('quarantine' in r for r in reasons))

    def test_unknown_dkim_signer_is_flagged_even_when_passing(self):
        s = parse_report(_with(UNKNOWN_SIGNER_ROW))
        self.assertEqual(len(s['flags']), 1)
        self.assertIn('mailvendor.example', s['flags'][0]['reason'])

    def test_known_domains_can_be_overridden(self):
        s = parse_report(_with(UNKNOWN_SIGNER_ROW),
                         known_dkim_domains={'getofferwise.ai', 'amazonses.com',
                                             'mailvendor.example'})
        self.assertTrue(s['ok'])

    def test_rejects_entity_declarations(self):
        bomb = (b'<?xml version="1.0"?><!DOCTYPE feedback [<!ENTITY a "aaaa">]>'
                b'<feedback>&a;</feedback>')
        with self.assertRaises(DmarcReportError):
            parse_report(bomb)

    def test_rejects_non_reports(self):
        for bad in (b'', b'not xml', b'<html></html>', _zip(b'x', name='readme.txt')):
            with self.assertRaises(DmarcReportError):
                parse_report(bad)

    def test_format_summary_mentions_flags(self):
        self.assertIn('nothing flagged', format_summary(parse_report(CLEAN)))
        self.assertIn('FLAGS', format_summary(parse_report(_with(SPOOFED_ROW))))


class TestCli(unittest.TestCase):
    def _run(self, data, tmp_name):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), tmp_name)
        with open(path, 'wb') as fh:
            fh.write(data)
        try:
            return subprocess.run([sys.executable, 'scripts/dmarc_check.py', path],
                                  capture_output=True, text=True, timeout=60)
        finally:
            os.remove(path)

    def test_exit_codes(self):
        self.assertEqual(self._run(_zip(CLEAN), '_dmarc_ok.zip').returncode, 0)
        self.assertEqual(self._run(_with(SPOOFED_ROW), '_dmarc_bad.xml').returncode, 1)
        self.assertEqual(self._run(b'junk', '_dmarc_junk.xml').returncode, 2)


class TestAdminEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from app import app
            from models import db, EmailSendLog
            cls.app, cls.db, cls.EmailSendLog = app, db, EmailSendLog
            cls.client = app.test_client(use_cookies=False)
            cls.key = os.environ['ADMIN_KEY']
            cls.available = True
        except Exception as e:  # pragma: no cover - environment problem
            cls.available, cls.reason = False, str(e)

    def setUp(self):
        if not self.available:
            self.skipTest(f'App not available: {self.reason}')
        with self.app.app_context():
            self.db.create_all()
            self.EmailSendLog.query.filter(
                self.EmailSendLog.subject == 'dmarc-test').delete()
            self.db.session.commit()

    tearDown = setUp

    def _post(self, data, name='report.zip', auth=True):
        url = '/api/admin/dmarc-report' + (f'?admin_key={self.key}' if auth else '')
        return self.client.post(url, data={'file': (io.BytesIO(data), name)},
                                content_type='multipart/form-data')

    def test_requires_admin(self):
        self.assertIn(self._post(_zip(CLEAN), auth=False).status_code, (401, 403, 302))

    def test_summarizes_upload_and_counts_our_sends(self):
        with self.app.app_context():
            for to in ('a@gmail.com', 'b@example.com'):
                self.db.session.add(self.EmailSendLog(
                    ts=datetime(2026, 10, 31, 12, 0), to_email=to,
                    email_type='other', subject='dmarc-test', success=True))
            self.db.session.add(self.EmailSendLog(  # outside the window
                ts=datetime(2026, 11, 1, 0, 30), to_email='c@gmail.com',
                email_type='other', subject='dmarc-test', success=True))
            self.db.session.commit()
        r = self._post(_zip(CLEAN))
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['total_messages'], 1)
        self.assertEqual(body['our_sends_in_window'], 2)
        self.assertEqual(body['our_sends_to_gmail_in_window'], 1)

    def test_flags_returned(self):
        body = self._post(_with(SPOOFED_ROW), name='r.xml').get_json()
        self.assertFalse(body['ok'])
        self.assertTrue(body['flags'])

    def test_bad_upload_is_400(self):
        self.assertEqual(self._post(b'junk', name='r.xml').status_code, 400)
        r = self.client.post(f'/api/admin/dmarc-report?admin_key={self.key}')
        self.assertEqual(r.status_code, 400)


if __name__ == '__main__':
    unittest.main()
