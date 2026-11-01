"""dmarc_report.py — v5.89.351

Parse DMARC aggregate (RUA) reports and flag anything worth a human look.

Mail providers (Google, Yahoo, Microsoft, ...) send one aggregate report per day
listing every IP that sent mail claiming to be from our domain, and whether it
passed DKIM / SPF alignment. Reading them by hand is tedious, so this module
turns a report (raw .xml, .xml.gz, or .zip as the providers attach them) into a
summary plus a list of flags.

A row is FLAGGED when:
  * DMARC failed for it (neither aligned DKIM nor aligned SPF passed) — either a
    spoofer or a legitimate sender we have not authorized yet; or
  * the receiver applied a disposition other than "none" (quarantine / reject),
    i.e. real mail of ours may have been junked; or
  * it passed DMARC but was signed by a DKIM domain we don't recognize (a new
    service sending as us that nobody set up on purpose).

Safety: reports arrive from outside, so the parser refuses DOCTYPE / ENTITY
declarations (no entity expansion attacks) and caps the decompressed size
(no zip / gzip bombs).

CLI:  python3 scripts/dmarc_check.py report.zip [more files...]
Admin: POST /api/admin/dmarc-report  (multipart field "file")
"""
import gzip
import io
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

# Domains whose DKIM signatures on our mail are expected. Resend signs as
# getofferwise.ai (selector "resend") and Amazon SES adds its own amazonses.com
# signature underneath.
OUR_DOMAIN = 'getofferwise.ai'
KNOWN_DKIM_DOMAINS = {'getofferwise.ai', 'send.getofferwise.ai', 'amazonses.com'}

MAX_XML_BYTES = 20 * 1024 * 1024  # a real daily report is a few KB


class DmarcReportError(ValueError):
    """The file is not a readable DMARC aggregate report."""


def _decompress(data: bytes, filename: str = '') -> bytes:
    """Return the report XML bytes from raw xml, gzip, or zip input."""
    if data[:2] == b'\x1f\x8b':  # gzip
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                out = gz.read(MAX_XML_BYTES + 1)
        except OSError as e:
            raise DmarcReportError(f'bad gzip file: {e}')
        if len(out) > MAX_XML_BYTES:
            raise DmarcReportError('report is too large once decompressed')
        return out
    if data[:4] == b'PK\x03\x04':  # zip
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise DmarcReportError(f'bad zip file: {e}')
        members = [i for i in zf.infolist() if i.filename.lower().endswith('.xml')]
        if not members:
            raise DmarcReportError('zip contains no .xml report')
        info = members[0]
        if info.file_size > MAX_XML_BYTES:
            raise DmarcReportError('report is too large once decompressed')
        with zf.open(info) as fh:
            out = fh.read(MAX_XML_BYTES + 1)
        if len(out) > MAX_XML_BYTES:
            raise DmarcReportError('report is too large once decompressed')
        return out
    if len(data) > MAX_XML_BYTES:
        raise DmarcReportError('report is too large')
    return data


def _text(el, path, default=''):
    found = el.find(path) if el is not None else None
    if found is None or found.text is None:
        return default
    return found.text.strip()


def _ts(value):
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    except (TypeError, ValueError):
        return value or ''


def parse_report(data: bytes, filename: str = '',
                 known_dkim_domains=None) -> dict:
    """Parse one aggregate report. Returns a JSON-serializable summary dict.

    Raises DmarcReportError for anything that is not a DMARC aggregate report.
    """
    if not data:
        raise DmarcReportError('empty file')
    known = {d.lower() for d in (known_dkim_domains or KNOWN_DKIM_DOMAINS)}
    xml_bytes = _decompress(data, filename)

    head = xml_bytes[:4096].upper()
    if b'<!DOCTYPE' in head or b'<!ENTITY' in xml_bytes.upper():
        raise DmarcReportError('DOCTYPE/ENTITY declarations are not allowed')
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise DmarcReportError(f'not valid XML: {e}')
    if root.tag != 'feedback':
        raise DmarcReportError(f'not a DMARC aggregate report (root <{root.tag}>)')

    meta = root.find('report_metadata')
    policy = root.find('policy_published')
    summary = {
        'reporter': _text(meta, 'org_name'),
        'report_id': _text(meta, 'report_id'),
        'begin': _ts(_text(meta, 'date_range/begin')),
        'end': _ts(_text(meta, 'date_range/end')),
        'domain': _text(policy, 'domain'),
        'policy': _text(policy, 'p'),
        'subdomain_policy': _text(policy, 'sp'),
        'pct': _text(policy, 'pct'),
        'total_messages': 0,
        'dmarc_pass_messages': 0,
        'dmarc_fail_messages': 0,
        'rows': [],
        'flags': [],
    }

    for rec in root.findall('record'):
        row = rec.find('row')
        try:
            count = int(_text(row, 'count', '0') or 0)
        except ValueError:
            count = 0
        pe_dkim = _text(row, 'policy_evaluated/dkim').lower()
        pe_spf = _text(row, 'policy_evaluated/spf').lower()
        disposition = _text(row, 'policy_evaluated/disposition').lower() or 'none'
        dmarc_pass = pe_dkim == 'pass' or pe_spf == 'pass'

        auth = rec.find('auth_results')
        dkim_results = [
            {'domain': _text(d, 'domain').lower(), 'result': _text(d, 'result').lower(),
             'selector': _text(d, 'selector')}
            for d in (auth.findall('dkim') if auth is not None else [])
        ]
        spf_results = [
            {'domain': _text(s, 'domain').lower(), 'result': _text(s, 'result').lower()}
            for s in (auth.findall('spf') if auth is not None else [])
        ]
        entry = {
            'source_ip': _text(row, 'source_ip'),
            'count': count,
            'header_from': _text(rec, 'identifiers/header_from').lower(),
            'disposition': disposition,
            'dkim_aligned': pe_dkim,
            'spf_aligned': pe_spf,
            'dmarc': 'pass' if dmarc_pass else 'fail',
            'dkim': dkim_results,
            'spf': spf_results,
        }
        summary['rows'].append(entry)
        summary['total_messages'] += count
        if dmarc_pass:
            summary['dmarc_pass_messages'] += count
        else:
            summary['dmarc_fail_messages'] += count

        reasons = []
        if not dmarc_pass:
            reasons.append('DMARC failed (no aligned DKIM or SPF pass): spoofing, '
                           'or a sender we have not authorized')
        if disposition != 'none':
            reasons.append(f'receiver applied "{disposition}" to this mail')
        if dmarc_pass:
            unknown = sorted({d['domain'] for d in dkim_results
                              if d['result'] == 'pass' and d['domain']
                              and d['domain'] not in known})
            if unknown:
                reasons.append('passed, but signed by unrecognized DKIM domain(s): '
                               + ', '.join(unknown))
        for reason in reasons:
            summary['flags'].append({'source_ip': entry['source_ip'], 'count': count,
                                     'reason': reason})

    summary['ok'] = not summary['flags']
    return summary


def format_summary(s: dict) -> str:
    """Human-readable one-report summary (used by the CLI)."""
    lines = [
        f"{s['reporter'] or 'unknown reporter'} · {s['domain']} · {s['begin']} → {s['end']}",
        f"  policy p={s['policy']} sp={s['subdomain_policy']} pct={s['pct']}",
        f"  messages: {s['total_messages']} (DMARC pass {s['dmarc_pass_messages']}, "
        f"fail {s['dmarc_fail_messages']})",
    ]
    for r in s['rows']:
        lines.append(f"  - {r['source_ip']}: {r['count']} msg, DMARC {r['dmarc']}, "
                     f"dkim={r['dkim_aligned']} spf={r['spf_aligned']}, {r['disposition']}")
    if s['flags']:
        lines.append('  FLAGS:')
        for f in s['flags']:
            lines.append(f"    ! {f['source_ip']} ({f['count']} msg): {f['reason']}")
    else:
        lines.append('  OK — nothing flagged')
    return '\n'.join(lines)
