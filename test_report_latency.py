"""
test_report_latency.py — report-generation latency fixes (v5.89.369).

1. The Yes/No checkbox regexes ran in O(L^2) per line. Browser (pdf.js) text puts
   a whole page on one line, so a real 19K-char disclosure took ~4s of CPU while
   holding the GIL (the whole one-process server froze). _finditer_from_run_starts
   is linear and must yield EXACTLY what re.finditer yields.
2. compact_text strips layout padding before text goes to a model.
3. Inspection chunks are read in parallel; page markers of both extractors split.
4. The research agent is resolved inside the engine, after document work.
5. A report's model read is shared: a prefetch is reused by /api/analyze.
"""
import os
import random
import re
import threading
import time
from unittest.mock import patch

import pytest

import document_parser as dp
from ai_json import compact_text

FORMAT_PATTERNS = [
    r'([^\[\n]+)[\[\(]([Xx✓✔])[\]\)]\s*(?:Yes|Y)\s*[\[\(]\s*[\]\)]\s*(?:No|N)',
    r'([^\[\n]+)[\[\(]\s*[\]\)]\s*(?:Yes|Y)\s*[\[\(]([Xx✓✔])[\]\)]\s*(?:No|N)',
    r'([^\[\n]+)\s*(?:Yes|Y)\s*[\[\(]([Xx✓✔])[\]\)]\s*(?:No|N)\s*[\[\(]\s*[\]\)]',
    r'([^\[\n]+)\s*(?:Yes|Y)\s*[\[\(]\s*[\]\)]\s*(?:No|N)\s*[\[\(]([Xx✓✔])[\]\)]',
]


def _pdfjs_page(words=900, seed=1):
    """One pdf.js-style page: everything on a single line, single spaces."""
    rnd = random.Random(seed)
    vocab = ['roof', 'the', 'water', 'heater', 'is', 'there', 'any', 'damage', 'yes',
             'no', 'seller', 'aware', 'of', 'property', 'leak', 'foundation', 'crack']
    parts = [rnd.choice(vocab) for _ in range(words)]
    parts[words // 2:words // 2] = ['Are', 'you', 'aware', 'of', 'any', 'roof', 'leaks?',
                                   'Yes', '[', ']', 'No', '[X]']
    return '=== Page 1 ===\n' + ' '.join(parts)


# ── 1. linear-time checkbox scan ─────────────────────────────────────────────

def test_run_start_scan_matches_finditer_exactly():
    rnd = random.Random(7)
    alpha = ['Yes', 'No', 'Y', 'N', '[X]', '[ ]', '(X)', '( )', '[x]', '✓', ' ', '  ',
             '\n', 'Roof leak? ', 'abc', '(', ')', '[', ']', 'y', 'n']
    texts = [_pdfjs_page(seed=s) for s in range(3)]
    texts += [''.join(rnd.choice(alpha) for _ in range(rnd.randint(1, 60))) for _ in range(2000)]
    for t in texts:
        for p in FORMAT_PATTERNS:
            want = [(m.span(), m.groups()) for m in re.finditer(p, t, re.IGNORECASE)]
            got = [(m.span(), m.groups()) for m in dp._finditer_from_run_starts(p, t)]
            assert got == want, (p, t[:80])


def test_disclosure_parse_is_fast_on_one_line_pages():
    # ~40K chars on long single lines; the old scan took several seconds here.
    text = '\n\n'.join(_pdfjs_page(words=1500, seed=s).replace('Page 1', f'Page {s}')
                       for s in range(1, 6))
    t0 = time.time()
    items = dp.DocumentParser()._extract_disclosures(text)
    assert time.time() - t0 < 1.0
    assert any('roof' in i.question.lower() for i in items)


# ── 2. compaction ────────────────────────────────────────────────────────────

def test_compact_text_strips_padding_keeps_words_and_pages():
    raw = "--- Page 1 ---\nRoof      covering        worn   \n\n\n\n  Gutters\tloose\n=== Page 2 ===\nOK"
    out = compact_text(raw)
    assert out == "--- Page 1 ---\nRoof covering worn\n\nGutters loose\n=== Page 2 ===\nOK"
    assert compact_text(out) == out
    assert compact_text('') == '' and compact_text(None) == ''


# ── 3. chunking + parallel read ──────────────────────────────────────────────

@pytest.mark.parametrize('marker', ['=== Page {} ===', '--- Page {} ---'])
def test_split_for_ai_splits_on_both_page_marker_styles(marker):
    p = dp.DocumentParser()
    page = 'x' * 25000
    text = ''.join(f"\n{marker.format(i)}\n{page}" for i in range(1, 5))
    chunks = p._split_for_ai(text)
    assert len(chunks) == 2
    assert ''.join(chunks) == text                     # never drops text
    assert all(c.lstrip('\n').startswith(marker.split('{}')[0]) for c in chunks)


def _clear_findings_cache():
    with dp._findings_lock:
        dp._findings_cache.clear()


def test_chunks_are_read_in_parallel_and_in_order(monkeypatch):
    _clear_findings_cache()
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    p = dp.DocumentParser()
    page = 'y' * 25000
    text = ''.join(f"\n=== Page {i} ===\n{page}" for i in range(1, 7))   # 3 chunks
    active, peak = [0], [0]
    lock = threading.Lock()

    def fake_chunk(self, client, chunk, idx, total):
        with lock:
            active[0] += 1; peak[0] = max(peak[0], active[0])
        time.sleep(0.3)
        with lock:
            active[0] -= 1
        return [f'finding-{idx}']

    with patch.object(dp.DocumentParser, '_ai_extract_chunk', fake_chunk), \
         patch('anthropic.Anthropic', lambda **k: object()):
        t0 = time.time()
        out = p._ai_extract_findings(text)
        elapsed = time.time() - t0
    assert out == ['finding-1', 'finding-2', 'finding-3']
    assert peak[0] == 3 and elapsed < 0.8


# ── 5. shared read (prefetch → analyze) ──────────────────────────────────────

def test_prefetch_is_reused_and_failures_are_not_cached(monkeypatch):
    _clear_findings_cache()
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    calls = []

    def fake_live(self, text):
        calls.append(text)
        time.sleep(0.2)
        return [] if 'FAIL' not in text else None

    report = 'Inspection report. ' * 50
    with patch.object(dp.DocumentParser, '_ai_extract_findings_live', fake_live):
        assert dp.prefetch_inspection_findings(report) is True
        assert dp.prefetch_inspection_findings(report) is False      # already in flight
        assert dp.DocumentParser()._ai_extract_findings(report) == []  # waits, reuses
        assert dp.DocumentParser()._ai_extract_findings(report + '   ') == []  # same after compaction
        assert len(calls) == 1

        bad = 'FAIL ' * 100
        assert dp.DocumentParser()._ai_extract_findings(bad) is None
        assert dp.DocumentParser()._ai_extract_findings(bad) is None
        assert len(calls) == 3                                         # failure re-read


def test_prefetched_findings_are_copies_and_analysis_reads_are_not_kept(monkeypatch):
    _clear_findings_cache()
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    calls = []

    def fake_live(self, t):
        calls.append(t)
        return [{'a': 1}]
    with patch.object(dp.DocumentParser, '_ai_extract_findings_live', fake_live):
        text = 'report text ' * 30
        assert dp.prefetch_inspection_findings(text) is True
        first = dp.DocumentParser()._ai_extract_findings(text)
        first[0]['a'] = 99
        assert dp.DocumentParser()._ai_extract_findings(text) == [{'a': 1}]
        assert len(calls) == 1
        # a read made by an analysis (no prefetch) is not kept for the next one
        other = 'another report ' * 30
        dp.DocumentParser()._ai_extract_findings(other)
        dp.DocumentParser()._ai_extract_findings(other)
        assert len(calls) == 3


def test_prefetch_needs_a_model_key(monkeypatch):
    _clear_findings_cache()
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    assert dp.prefetch_inspection_findings('Inspection report. ' * 50) is False


def test_prefetch_endpoint_gated_on_credits(app):
    from models import db, User
    with app.app_context():
        db.create_all()
        rich = User.query.filter_by(email='prefetch-rich@example.com').first() or User(
            email='prefetch-rich@example.com', name='R', auth_provider='email', analysis_credits=3)
        broke = User.query.filter_by(email='prefetch-broke@example.com').first() or User(
            email='prefetch-broke@example.com', name='B', auth_provider='email', analysis_credits=0)
        db.session.add_all([rich, broke]); db.session.commit()
        ids = rich.id, broke.id
    c = app.test_client()
    with patch('document_parser.prefetch_inspection_findings', return_value=True) as pf:
        with c.session_transaction() as s:
            s['_user_id'] = str(ids[1]); s['_fresh'] = True
        r = c.post('/api/analyze/prefetch', json={'inspection_report_text': 'x' * 500})
        assert r.status_code == 202 and r.get_json()['started'] is False
        assert pf.call_count == 0
        with c.session_transaction() as s:
            s['_user_id'] = str(ids[0]); s['_fresh'] = True
        r = c.post('/api/analyze/prefetch', json={'inspection_report_text': 'x' * 500})
        assert r.status_code == 202 and r.get_json()['started'] is True
        assert pf.call_count == 1


# ── 4. research resolved inside the engine ──────────────────────────────────

def _bp():
    from risk_scoring_model import BuyerProfile
    return BuyerProfile(max_budget=950000, repair_tolerance='moderate', ownership_duration='3-7',
                        biggest_regret='', replaceability='somewhat_unique', deal_breakers=[])


_DISC = 'Roof leaks? Yes [X] No [ ] The roof leaked in 2020.'
_INSP = '=== Page 1 ===\nRoof: active leak observed at north slope.'


def test_engine_resolves_research_once(monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    from offerwise_intelligence import OfferWiseIntelligence
    calls = []
    eng = OfferWiseIntelligence()
    orig_xref = eng.cross_ref_engine.cross_reference
    eng.cross_ref_engine.cross_reference = lambda *a, **k: (calls.append('xref'), orig_xref(*a, **k))[1]

    def resolver():
        calls.append('research')
        return {'tool_results': [], 'profile': {}}
    eng.analyze_property(seller_disclosure_text=_DISC, inspection_report_text=_INSP,
                         property_price=900000, buyer_profile=_bp(),
                         property_address='1 Main St, San Jose, CA 95125', research_resolver=resolver)
    assert sorted(calls) == ['research', 'xref']


def test_cross_reference_overlaps_public_records_check(monkeypatch):
    """v5.89.370: the two model calls after the report read run concurrently."""
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    from offerwise_intelligence import OfferWiseIntelligence
    eng = OfferWiseIntelligence()
    spans = {}
    orig_xref = eng.cross_ref_engine.cross_reference

    def slow_xref(*a, **k):
        t0 = time.time(); time.sleep(0.4); r = orig_xref(*a, **k); spans['xref'] = (t0, time.time()); return r

    def slow_ev(**k):
        t0 = time.time(); time.sleep(0.4); spans['ev'] = (t0, time.time()); return []
    eng.cross_ref_engine.cross_reference = slow_xref
    eng.ai_helper.enabled = True
    eng.ai_helper.cross_reference_against_public_records = slow_ev
    eng.analyze_property(seller_disclosure_text=_DISC, inspection_report_text=_INSP,
                         property_price=900000, buyer_profile=_bp(),
                         property_address='1 Main St, San Jose, CA 95125',
                         research_data={'tool_results': [], 'profile': {'property_type': 'SFH'}})
    (xs, xe), (es, ee) = spans['xref'], spans['ev']
    assert xs < ee and es < xe, spans          # the two intervals overlap


def test_engine_reports_real_stages_in_order(monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    from offerwise_intelligence import OfferWiseIntelligence
    seen = []
    OfferWiseIntelligence().analyze_property(
        seller_disclosure_text=_DISC, inspection_report_text=_INSP, property_price=900000,
        buyer_profile=_bp(), property_address='1 Main St, San Jose, CA 95125',
        progress_callback=lambda stage, msg, pct: seen.append((stage, pct)))
    stages = [s for s, _ in seen]
    assert stages == ['parsing', 'reading_report', 'crossref', 'risk', 'offer']
    pcts = [p for _, p in seen]
    assert pcts == sorted(pcts)


def test_a_failing_progress_callback_never_breaks_the_analysis(monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    from offerwise_intelligence import OfferWiseIntelligence

    def boom(*a):
        raise RuntimeError('ui gone')
    r = OfferWiseIntelligence().analyze_property(
        seller_disclosure_text=_DISC, inspection_report_text=_INSP, property_price=900000,
        buyer_profile=_bp(), property_address='1 Main St, San Jose, CA 95125', progress_callback=boom)
    assert r is not None


def test_report_stage_only_moves_own_running_job_forward():
    import analysis_routes as ar
    ar._ANALYSIS_JOBS['jobA'] = {'status': 'running', 'user_id': 7, 'pct': 3}
    ar._ANALYSIS_JOBS['jobB'] = {'status': 'complete', 'user_id': 7, 'pct': 100}
    try:
        ar._report_stage('jobA', 8, 'crossref', 'x', 50)          # other user: ignored
        assert ar._ANALYSIS_JOBS['jobA']['pct'] == 3
        ar._report_stage('jobA', 7, 'crossref', 'Comparing', 50)
        assert ar._ANALYSIS_JOBS['jobA']['stage'] == 'crossref' and ar._ANALYSIS_JOBS['jobA']['pct'] == 50
        ar._report_stage('jobA', 7, 'parsing', 'back', 10)        # never backwards
        assert ar._ANALYSIS_JOBS['jobA']['pct'] == 50
        ar._report_stage('jobB', 7, 'risk', 'x', 75)               # finished: ignored
        assert 'stage' not in ar._ANALYSIS_JOBS['jobB']
        ar._report_stage('', 7, 'risk', 'x', 75)                   # no job: no-op
        ar._report_stage('nope', 7, 'risk', 'x', 75)
    finally:
        ar._ANALYSIS_JOBS.pop('jobA', None); ar._ANALYSIS_JOBS.pop('jobB', None)


# ── scanned documents: page-range transcription ─────────────────────────────

def _scan_b64(pages):
    import base64, io, PyPDF2
    w = PyPDF2.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=612, height=792)
    buf = io.BytesIO(); w.write(buf)
    return base64.b64encode(buf.getvalue()).decode()


class _FakeVision:
    """Fake client: each streamed call 'transcribes' its PDF's page count."""
    def __init__(self, fail_first=(), fail_always=(), delay=0.2):
        self.fail_first, self.fail_always, self.delay = set(fail_first), set(fail_always), delay
        self.calls, self.active, self.peak = [], 0, 0
        self.lock = threading.Lock()
        outer = self

        class _Stream:
            def __init__(s, kw): s.kw = kw
            def __enter__(s):
                import base64, io, PyPDF2
                data = s.kw['messages'][0]['content'][0]['source']['data']
                s.n = len(PyPDF2.PdfReader(io.BytesIO(base64.b64decode(data))).pages)
                note = s.kw['messages'][0]['content'][1]['text']
                s.first = int(re.search(r'pages (\d+)-', note).group(1)) if 'contains pages' in note else 1
                with outer.lock:
                    outer.calls.append(s.first); outer.active += 1; outer.peak = max(outer.peak, outer.active)
                time.sleep(outer.delay)
                with outer.lock:
                    outer.active -= 1
                if s.first in outer.fail_always or (s.first in outer.fail_first and outer.calls.count(s.first) == 1):
                    raise RuntimeError('overloaded')
                return s
            def __exit__(s, *a): return False
            def get_final_text(s): return f'TRANSCRIPT {s.first} ({s.n} pages) ' + 'x' * 120
            def get_final_message(s): return None

        class _Msgs:
            def stream(self, **kw): return _Stream(kw)
        self.messages = _Msgs()


def _vision(monkeypatch, fake, pages):
    import pdf_handler
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    monkeypatch.setattr('anthropic.Anthropic', lambda **k: fake)
    monkeypatch.setattr('ai_cost_tracker.track_ai_call', lambda *a, **k: None)
    return pdf_handler.extract_text_via_vision(_scan_b64(pages), document_type='seller_disclosure')


def test_long_scan_is_transcribed_in_parallel_page_ranges(monkeypatch):
    fake = _FakeVision()
    r = _vision(monkeypatch, fake, 20)                  # 6+6+6+2 pages
    assert sorted(fake.calls) == [1, 7, 13, 19] and fake.peak >= 3
    text = r['text']
    assert [int(m) for m in re.findall(r'=== Page (\d+) ===', text)] == [1, 7, 13, 19]
    assert text.index('TRANSCRIPT 1 ') < text.index('TRANSCRIPT 7 ') < text.index('TRANSCRIPT 19 ')
    assert 'TRANSCRIPT 19 (2 pages)' in text


def test_short_scan_keeps_a_single_call(monkeypatch):
    fake = _FakeVision()
    r = _vision(monkeypatch, fake, 5)
    assert fake.calls == [1] and '=== Page' not in r['text']


def test_a_failed_page_range_is_retried_once(monkeypatch):
    fake = _FakeVision(fail_first={7})
    r = _vision(monkeypatch, fake, 12)
    assert r is not None and fake.calls.count(7) == 2


def test_no_partial_transcript_when_a_range_keeps_failing(monkeypatch):
    fake = _FakeVision(fail_always={7})
    assert _vision(monkeypatch, fake, 12) is None
