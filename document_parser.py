"""
OfferWise Document Parser v3.0 - COMPLETE REWRITE
Problem-first extraction: Only identifies actual issues, not noise.
"""

from model_config import SONNET
from dataclasses import dataclass
from typing import List, Dict, Optional, Tuple
from enum import Enum
import re
import logging
from datetime import datetime


class Severity(Enum):
    """Severity levels for inspection findings"""
    CRITICAL = "critical"
    MAJOR = "major"
    MODERATE = "moderate"
    MINOR = "minor"
    INFORMATIONAL = "informational"


class IssueCategory(Enum):
    """Categories for property issues"""
    FOUNDATION_STRUCTURE = "foundation_structure"
    ROOF_EXTERIOR = "roof_exterior"
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    HVAC = "hvac_systems"
    ENVIRONMENTAL = "environmental"
    LEGAL_TITLE = "legal_title"
    HOA = "insurance_hoa"
    # v5.89.338: honest bucket for findings that are none of the above (insulation,
    # appliances, irrigation, interior finishes, fireplace...). Before this existed,
    # every unmapped finding was silently filed under FOUNDATION_STRUCTURE — the
    # mechanism behind the fabricated "Foundation & Structure · CRITICAL" line.
    GENERAL = "general"



# ── Inspection-findings read sharing (v5.89.369) ───────────────────────────────
# Reading a report is the slowest step of an analysis (output-bound Sonnet calls,
# ~1 min per chunk). The browser starts the read as soon as the buyer attaches
# the report (POST /api/analyze/prefetch), so it usually finishes while they fill
# in the address and price; /api/analyze then reuses it. Prefetched reads are
# kept for _FINDINGS_TTL_S; reads made by an analysis are shared only while in
# flight. Keyed by a hash of the compacted text, so only a read of the identical
# document is reused. Per process (production runs one gunicorn worker); a miss
# just reads live.
import hashlib as _hashlib
import threading as _threading
import time as _time
from collections import OrderedDict as _OrderedDict
from concurrent.futures import Future as _Future

_FINDINGS_TTL_S = 1800      # keep a finished read this long
_FINDINGS_WAIT_S = 300      # how long /api/analyze waits for an in-flight read
_FINDINGS_MAX = 64
_findings_lock = _threading.Lock()
_findings_cache = _OrderedDict()   # key -> (created_ts, Future[list|None])
_prefetch_pool = None


def _findings_key(text: str) -> str:
    return _hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()


def _findings_claim(key: str):
    """(future, owner). owner=True: no read of this text exists yet; the caller
    must do it and call _findings_settle. owner=False: wait on the future."""
    now = _time.time()
    with _findings_lock:
        for k, (ts, f) in list(_findings_cache.items()):
            if f.done() and now - ts > _FINDINGS_TTL_S:
                del _findings_cache[k]
        hit = _findings_cache.get(key)
        if hit is not None:
            _findings_cache.move_to_end(key)
            return hit[1], False
        fut = _Future()
        _findings_cache[key] = (now, fut)
        while len(_findings_cache) > _FINDINGS_MAX:
            _findings_cache.popitem(last=False)
        return fut, True


def _findings_settle(key: str, fut, result, keep: bool = False) -> None:
    """Publish a read to anyone waiting on it. Only prefetched reads are kept
    (keep=True) for later /api/analyze calls; a read made during an analysis is
    shared only while in flight. Failures are never kept."""
    import copy
    if result is None or not keep:
        with _findings_lock:
            hit = _findings_cache.get(key)
            if hit is not None and hit[1] is fut:
                del _findings_cache[key]
    if not fut.done():
        fut.set_result(copy.deepcopy(result) if result is not None else None)


def _current_app_or_none():
    try:
        from flask import current_app, has_app_context
        return current_app._get_current_object() if has_app_context() else None
    except Exception:
        return None


def _parallel_map(fn, items, max_workers: int):
    """ThreadPoolExecutor.map that carries the Flask app context into the
    workers, so per-call telemetry (AIParseEvent, cost tracking) still records."""
    from concurrent.futures import ThreadPoolExecutor
    app = _current_app_or_none()

    def _wrapped(x):
        if app is None:
            return fn(x)
        with app.app_context():
            return fn(x)

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='ai_chunk') as ex:
        return list(ex.map(_wrapped, items))


def prefetch_inspection_findings(text: str) -> bool:
    """Start the model's read of an inspection report in the background.

    Returns True when a read was started, False when one already exists for this
    text (finished or in flight) or no model is configured. Never raises."""
    global _prefetch_pool
    import os
    try:
        from ai_json import compact_text
        if not text or not os.environ.get('ANTHROPIC_API_KEY'):
            return False
        body = compact_text(text.replace('\x00', ''))
        if len(body) < 200:
            return False
        key = _findings_key(body)
        fut, owner = _findings_claim(key)
        if not owner:
            return False
        app = _current_app_or_none()

        def _job():
            result = None
            try:
                if app is not None:
                    with app.app_context():
                        result = DocumentParser()._ai_extract_findings_live(body)
                else:
                    result = DocumentParser()._ai_extract_findings_live(body)
            except Exception as e:
                logging.warning(f"🧠 AI prefetch failed: {e}")
            finally:
                _findings_settle(key, fut, result, keep=True)

        with _findings_lock:
            if _prefetch_pool is None:
                from concurrent.futures import ThreadPoolExecutor
                _prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='ai_prefetch')
        _prefetch_pool.submit(_job)
        return True
    except Exception as e:
        logging.warning(f"🧠 AI prefetch not started: {e}")
        return False


_RUN_BREAK_RE = re.compile(r'[\[\n]')


def _finditer_from_run_starts(pattern: str, text: str):
    """re.finditer(pattern, text, re.IGNORECASE) for the Yes/No checkbox patterns,
    in linear instead of quadratic time. Yields exactly the same matches.

    Those patterns start with ([^\[\n]+): a run of characters that are neither
    '[' nor a newline. Browser-extracted text (pdf.js) puts a whole page on one
    line, so a run can be thousands of characters long, and re.finditer retries
    the pattern from EVERY position in it, each attempt scanning to the end of
    the run: O(L^2) per page, ~4s on a real 19K-char disclosure, and the regex
    engine holds the GIL the whole time.

    Only one attempt per run is needed. If a match starts at position p inside a
    run, a match also starts at p-1 (the leading group is one character longer),
    so the leftmost match always starts where the run starts or where the scan
    resumes after the previous match. If the attempt there fails, nothing in the
    rest of that run can match, so we jump past the next '[' or newline."""
    rx = re.compile(pattern, re.IGNORECASE)
    pos, n = 0, len(text)
    while pos < n:
        m = rx.match(text, pos)
        if m:
            yield m
            pos = m.end() if m.end() > pos else pos + 1
            continue
        brk = _RUN_BREAK_RE.search(text, pos)
        if not brk:
            return
        pos = brk.end()

@dataclass
class InspectionFinding:
    """A single issue found during inspection"""
    category: IssueCategory
    severity: Severity
    location: str
    description: str
    recommendation: str
    estimated_cost_low: Optional[float] = None
    estimated_cost_high: Optional[float] = None
    safety_concern: bool = False
    requires_specialist: bool = False
    raw_text: str = ""
    
    # AI-enhanced fields (Phase 1)
    confidence: float = 1.0  # 0.0 to 1.0
    confidence_explanation: str = ""
    verified: bool = False  # Verified against source document?
    evidence: List[str] = None  # Supporting quotes from source
    
    # SOURCE TRACKING (v5.50.0 - Screenshot Evidence Feature)
    source_page: Optional[int] = None  # Page number in source document (1-indexed)
    source_document: Optional[str] = None  # 'disclosure' or 'inspection'
    source_quote: Optional[str] = None  # Exact quote from document (for highlighting)
    
    # COST SOURCE TRACKING (v5.55.8 - Credibility)
    cost_from_document: bool = False  # True = extracted from text, False = industry estimate

    # v5.89.341: the contractor trade this finding belongs to (see trades.py). Drives the
    # itemized "Confirmed repairs" grouping, label and per-finding baseline cost. The
    # coarse `category` above is what the risk model scores on.
    trade: str = ''
    
    def __post_init__(self):
        if self.evidence is None:
            self.evidence = []


@dataclass
class CrossReferenceMatch:
    """Match between disclosure and inspection finding"""
    disclosure_item: 'DisclosureItem'
    inspection_finding: InspectionFinding
    match_type: str  # "consistent", "contradiction", "undisclosed", "disclosed_not_found"
    confidence: float  # 0.0 to 1.0
    explanation: str
    risk_impact: str  # "increases_risk", "neutral", "decreases_risk"


@dataclass
class DisclosureItem:
    """Item from seller disclosure"""
    category: str
    question: str
    disclosed: Optional[bool]  # True = seller said yes, False = said no, None = unanswered (v5.89.354)
    details: Optional[str] = None
    raw_text: str = ""
    
    # SOURCE TRACKING (v5.50.0 - Screenshot Evidence Feature)
    source_page: Optional[int] = None  # Page number in source document (1-indexed)
    source_quote: Optional[str] = None  # Exact quote from document


@dataclass
class PropertyDocument:
    """Parsed property document"""
    property_address: str
    document_type: str
    parse_date: datetime
    inspection_findings: List[InspectionFinding] = None
    disclosure_items: List[DisclosureItem] = None
    content: str = ""
    # v5.89.338: how the findings were produced — 'ai' (Claude read the full
    # document), 'rules_fallback' (keyword parser, only when the AI call failed),
    # or 'none'. Downstream uses this to flag low confidence honestly.
    extraction_method: str = "none"

    def __post_init__(self):
        if self.inspection_findings is None:
            self.inspection_findings = []
        if self.disclosure_items is None:
            self.disclosure_items = []


class DocumentParser:
    """
    Completely rewritten parser focused on PROBLEM DETECTION.
    
    Philosophy:
    - Only extract actual issues/problems
    - Ignore maintenance recommendations
    - Skip positive statements entirely
    - Focus on quality over quantity (5-10 real issues vs 166 noise)
    """
    
    def __init__(self):
        self.problem_indicators = self._load_problem_indicators()
        self.positive_indicators = self._load_positive_indicators()
        self.noise_patterns = self._load_noise_patterns()
        self.severity_keywords = self._load_severity_keywords()
        self.cost_pattern = re.compile(r'\$\s*(\d[\d,]*)\s*(?:to|-)\s*\$?\s*(\d[\d,]*)')
        
    def _load_problem_indicators(self) -> List[str]:
        """Keywords that indicate an actual PROBLEM (not just observation)"""
        return [
            # Damage/deterioration
            'damage', 'damaged', 'deterioration', 'deteriorated', 'rot', 'rotted',
            'decay', 'corroded', 'corrosion', 'rust', 'rusted',
            
            # Structural issues
            'crack', 'cracked', 'cracking', 'settlement', 'settling', 'sagging',
            'slope', 'unlevel', 'uneven', 'bowing', 'bulging',
            
            # Failures/malfunctions
            'fail', 'failed', 'failing', 'not working', 'not functioning',
            'did not function', 'does not function', 'not operate', 'could not be operated',
            'inoperable', 'broken', 'defective', 'malfunction',
            
            # Leaks/moisture
            'leak', 'leaking', 'leakage', 'water intrusion', 'moisture intrusion',
            'standing water', 'pooling', 'stain', 'staining',
            
            # Missing/improper
            'missing', 'absent', 'improper', 'improperly', 'incorrect', 'inadequate',
            'insufficient', 'lack of', 'not present',
            
            # Safety concerns
            'hazard', 'dangerous', 'unsafe', 'safety concern', 'fire hazard',
            'shock hazard', 'trip hazard',
            
            # Code violations
            'not to code', 'code violation', 'unpermitted', 'illegal',
            
            # End of life
            'past its useful life', 'end of life', 'needs replacement', 'should be replaced',
            'requires replacement',
            
            # Professional assessment needed
            'requires immediate attention', 'significant concern', 'major concern',
            'recommend evaluation', 'recommend assessment', 'further evaluation needed',
            
            # Specific problems
            'mold', 'mildew', 'pest', 'termite', 'infestation',
            'foundation crack', 'roof damage', 'electrical hazard',
            
            # NEW: Additional problem indicators
            'intrusion', 'blockage', 'blocked', 'clogged', 'obstruction',
            'overheating', 'burning', 'burn', 'charring', 'scorching',
            'slow drainage', 'poor drainage', 'drainage problem',
            'sewer problem', 'sewage', 'backup',
            'tree root', 'root damage',
            'active leak', 'active water', 'water damage',
            'panel issue', 'wiring issue', 'electrical problem',
            'extensive', 'severe', 'serious', 'critical',
            'needs repair', 'requires repair', 'repair needed',
            
            # v5.59.24: Missing common problem words
            'failure', 'loose', 'disconnected', 'detached', 'worn',
            # (note: "loose-fill" insulation is excluded in _indicates_problem)
            'exposed wiring', 'exposed wire', 'signs of failure'
        ]
    
    def _load_positive_indicators(self) -> List[str]:
        """Phrases that indicate NO PROBLEMS - skip these entirely"""
        return [
            # Explicit "no issues"
            'no issues', 'no problems', 'no concerns', 'no defects', 'no damage',
            'no cracks', 'no leaks', 'no evidence', 'no signs', 'no visible',
            
            # Good condition
            'in good condition', 'in excellent condition', 'in very good condition',
            'in satisfactory condition', 'appears good', 'appears excellent',
            
            # Functioning properly
            'functioning properly', 'working properly', 'operating normally',
            'working as intended', 'operating correctly', 'functions well',
            
            # Proper installation/maintenance
            'properly installed', 'properly maintained', 'well maintained',
            'adequate', 'acceptable', 'satisfactory',
            
            # Meets standards
            'meets code', 'meets standards', 'up to code', 'passes inspection',
            'within normal', 'typical for age',
            
            # Professional confirmation
            'engineer confirms', 'specialist confirms', 'inspection confirms',
            'report confirms', 'reviewed - good', 'reviewed - excellent'
        ]
    
    def _load_noise_patterns(self) -> List[re.Pattern]:
        """Patterns that indicate noise (headers, photos, etc) - skip these"""
        return [
            re.compile(r'^={3,}'),  # Dividers
            re.compile(r'^-{3,}'),  # Dashes
            re.compile(r'^Photos?:', re.IGNORECASE),  # Photo references
            re.compile(r'^[A-Z\s&]{10,}:?\s*$'),  # Section headers (all caps)
            re.compile(r'Page\s+\d+\s+of\s+\d+', re.IGNORECASE),  # Page numbers
            re.compile(r'^TYPE:|^AGE:|^CONDITION:|^SIZE:', re.IGNORECASE),  # Spec lines
            re.compile(r'^Continue|^Monitor|^Maintain|^Keep', re.IGNORECASE),  # Maintenance
            re.compile(r'Recommendations?:\s*$', re.IGNORECASE),  # Recommendation headers
            re.compile(r'^Budget for', re.IGNORECASE),  # Future budgeting
            re.compile(r'^Consider\s+', re.IGNORECASE),  # Considerations
            re.compile(r'www\.|@|\.com', re.IGNORECASE),  # Contact info
            re.compile(r'Inspector:|Client:|Report Date:', re.IGNORECASE),  # Report metadata
            # Form field labels with None/N/A values (v5.52.6)
            re.compile(r'^[A-Z\s]+:\s*(None|N/?A|No|n/a)\s*$', re.IGNORECASE),  # "FINDINGS: None", "CONCERNS: N/A"
            re.compile(r':\s*(None|N/?A)\s*$', re.IGNORECASE),  # Any field ending with ": None" or ": N/A"
        ]
    
    def _load_severity_keywords(self) -> Dict[Severity, List[str]]:
        """Keywords that indicate severity level"""
        return {
            Severity.CRITICAL: [
                'immediate', 'critical', 'severe', 'major concern', 'safety hazard',
                'dangerous', 'unsafe', 'emergency', 'requires immediate',
                'structural failure', 'imminent', 'catastrophic'
            ],
            Severity.MAJOR: [
                'significant', 'substantial', 'major', 'serious', 'extensive',
                'large', 'widespread', 'considerable', 'severe', 'important'
            ],
            Severity.MODERATE: [
                'moderate', 'noticeable', 'visible', 'apparent', 'typical',
                'common', 'minor but', 'should be addressed'
            ],
            Severity.MINOR: [
                'minor', 'small', 'cosmetic', 'slight', 'minimal',
                'easy fix', 'simple repair', 'inexpensive'
            ]
        }
    
    def parse_inspection_report(
        self, 
        pdf_text: str, 
        property_address: str = None
    ) -> PropertyDocument:
        """
        Parse inspection report — AI-first, rules-validated.
        
        Architecture (inverted in v5.85.55):
        1. Claude reads the full document and extracts structured findings
        2. Regex parser runs independently as a safety net
        3. Results are merged: Claude findings are primary, regex fills gaps
        4. If Claude fails (529, timeout), falls back to regex-only
        """
        
        if not property_address:
            property_address = self._extract_address(pdf_text)
        
        doc = PropertyDocument(
            property_address=property_address or "Unknown",
            document_type="inspection_report",
            parse_date=datetime.now(),
            content=pdf_text
        )
        
        # ── Step 1: Claude reads the document (primary) ──────────────────
        # v5.89.338: _ai_extract_findings now returns None when the AI call FAILED
        # (no key, exception, unparseable JSON) and a list — possibly EMPTY — when it
        # succeeded. An empty list is a real answer ("this report has no defects")
        # and must NOT trigger the rules fallback. Before this, "AI found nothing"
        # and "AI unavailable" were the same value ([]), so a clean report was
        # handed to the keyword parser, which then manufactured findings out of
        # TREC boilerplate (13180 Edgemont: 21 "findings", 15 of them disclaimers).
        ai_findings = None
        try:
            ai_findings = self._ai_extract_findings(pdf_text)
            if ai_findings is not None:
                logging.info(f"🧠 AI parser: {len(ai_findings)} findings extracted")
        except Exception as e:
            logging.warning(f"🧠 AI parser unavailable ({e}), falling back to rules")
            ai_findings = None
        ai_succeeded = ai_findings is not None
        
        # ── Step 2: Regex parser runs only as a FALLBACK ────────────────
        # v5.89.333: previously the rules parser always ran and its findings were
        # MERGED into the AI findings ("fill gaps"). That merge was the source of
        # fabricated findings: the rules parser (_extract_problems) keyword-matches
        # sentences, and its negation/positive guards have holes — e.g. "No indications
        # of significant foundation movement were observed" slips through ("movement"
        # isn't in the negation vocabulary), and legal/microbial disclaimers containing
        # "structural"/"critical" slip through too. Those become FOUNDATION·CRITICAL
        # findings priced at $25-60k. Because the AI correctly does NOT flag a foundation
        # problem (there is none), the merge treated the fabricated rules finding as
        # "something AI missed" and ADDED it. Confirmed on 13180 Edgemont, Frisco TX:
        # both the disclosure and inspection state the foundation is sound, yet the
        # report invented a critical foundation issue. Fix: when AI extraction succeeds,
        # it is authoritative — do not merge rules "additions". Rules only run when AI
        # fails entirely.
        if ai_succeeded:
            doc.inspection_findings = ai_findings
            doc.extraction_method = 'ai'
            logging.info(f"🧠 AI authoritative: {len(ai_findings)} findings "
                        f"(rules merge disabled — was a fabrication source)")
        elif getattr(self, '_last_ai_failure', None) == 'call_failed':
            # v5.89.355: the reader is configured but every chunk failed
            # (truncation, parse error, API error). Report nothing rather than
            # hand the document to the keyword parser; analysis_routes turns
            # 'ai_failed' into a low-confidence report that says the document
            # could not be read.
            doc.inspection_findings = []
            doc.extraction_method = 'ai_failed'
            logging.error("🧠 AI reader failed on every chunk — zero findings, "
                          "no keyword fallback (it fabricates)")
        else:
            rules_findings = self._extract_problems(pdf_text)
            doc.inspection_findings = rules_findings
            doc.extraction_method = 'rules_fallback'
            logging.warning(f"📏 AI unavailable — rules-only fallback: "
                            f"{len(rules_findings)} findings (low confidence)")

        # ── PROVENANCE GATE (v5.89.335) ─────────────────────────────────
        # Every finding must be tethered to text that actually appears in the document.
        # Three surgical fixes to the extraction/prompt/merge paths each failed to stop
        # the fabricated "FOUNDATION & STRUCTURE" finding on 13180 Edgemont — because the
        # fabrication can enter through more than one path. This gate is path-independent:
        # whatever produced a finding, if its source_quote / raw_text does NOT appear in
        # the actual document, the finding is a fabrication and is dropped. A real finding
        # always has a real sentence behind it; an invented one cannot produce a quote
        # that matches the source. This enforces the standing rule: build only from real
        # specimens, never invent.
        doc.inspection_findings = self._gate_findings_by_provenance(
            doc.inspection_findings, pdf_text)

        return doc

    @staticmethod
    def _normalize_for_match(s: str) -> str:
        """Lowercase and collapse whitespace/punctuation for a forgiving substring test
        (PDF extraction introduces spacing/hyphenation noise, so exact match is too strict)."""
        import re
        return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9 ]+', ' ', (s or '').lower())).strip()

    def _gate_findings_by_provenance(self, findings, document_text):
        """Drop findings whose source text is not present in the document.

        A finding passes if a meaningful span of its source_quote (or raw_text, or a
        distinctive run of its description) actually appears in the document. Fabricated
        findings — e.g. a foundation finding on a house whose inspection says the
        foundation is sound — cannot pass, because no supporting sentence exists to quote.

        Matching is resilient to PDF line-wrapping: instead of requiring an exact
        contiguous substring (which breaks on wrapped lines and hyphenation), it checks
        that a long enough run of consecutive words from the quote appears consecutively
        in the document. Real quotes share a long word-run with the source; a fabricated
        quote does not.
        """
        if not findings:
            return findings
        doc_tokens = self._normalize_for_match(document_text).split()
        if len(doc_tokens) < 6:
            return findings  # can't verify without document text; don't silently drop
        doc_joined = ' ' + ' '.join(doc_tokens) + ' '

        # A quote is verified if any window of N consecutive words from it appears
        # verbatim (as a word run) in the document.
        WINDOW = 6

        def run_matches(quote):
            q = self._normalize_for_match(quote).split()
            if len(q) < WINDOW:
                # short quote: require the whole thing to appear as a run
                return len(q) >= 3 and (' ' + ' '.join(q) + ' ') in doc_joined
            for i in range(0, len(q) - WINDOW + 1):
                window = ' ' + ' '.join(q[i:i + WINDOW]) + ' '
                if window in doc_joined:
                    return True
            return False

        kept, dropped = [], []
        for f in findings:
            candidates = [
                getattr(f, 'source_quote', '') or '',
                getattr(f, 'raw_text', '') or '',
                getattr(f, 'description', '') or '',
            ]
            candidates.extend(getattr(f, 'evidence', None) or [])

            verified = any(run_matches(c) for c in candidates if c)
            if verified:
                f.verified = True
                kept.append(f)
            else:
                dropped.append(f)

        if dropped:
            cats = ', '.join(sorted({str(getattr(d, 'category', '?')) for d in dropped}))
            logging.warning(
                "🛡️ Provenance gate dropped %d unverifiable finding(s) [%s] — source "
                "text not found in document (fabrication guard). Kept %d.",
                len(dropped), cats, len(kept))
        return kept
    
    # v5.89.338: the AI extractor reads the WHOLE document. Previously it kept only
    # the first 7,000 + last 7,000 characters. On a typical TREC report (40k+ chars
    # client-side) that is the cover/boilerplate pages plus the contract pages —
    # every actual finding sits in the discarded middle. Claude then correctly
    # reported nothing, the code treated "nothing" as failure, and the keyword
    # parser fabricated findings from the boilerplate it COULD see. Sonnet's
    # context comfortably holds a full report; for very long documents we chunk
    # on page boundaries and concatenate the findings.
    AI_CHUNK_CHARS = 60000
    AI_CHUNK_PARALLEL = 4   # chunks read concurrently (one report rarely has more)

    def _split_for_ai(self, text: str) -> List[str]:
        """Split on page markers into chunks of <= AI_CHUNK_CHARS. A document that
        fits is returned as a single chunk. Never drops text."""
        import re as _re
        if len(text) <= self.AI_CHUNK_CHARS:
            return [text]
        # page markers: '=== Page N ===' (browser/pdf.js) or '--- Page N ---' (server)
        pieces = _re.split(r'(?=\n*(?:={3}|-{3})\s*Page\s*\d+[^\n]*(?:={3}|-{3}))', text)
        chunks, cur = [], ''
        for piece in pieces:
            if not piece:
                continue
            if cur and len(cur) + len(piece) > self.AI_CHUNK_CHARS:
                chunks.append(cur)
                cur = piece
            else:
                cur += piece
            # a single "page" longer than the budget (no markers) — hard split
            while len(cur) > self.AI_CHUNK_CHARS:
                chunks.append(cur[:self.AI_CHUNK_CHARS])
                cur = cur[self.AI_CHUNK_CHARS:]
        if cur:
            chunks.append(cur)
        return chunks

    def _ai_extract_findings(self, text: str) -> Optional[List[InspectionFinding]]:
        """
        Claude reads the inspection report and extracts structured findings.
        Returns InspectionFinding objects compatible with the rest of the pipeline.

        Return contract (v5.89.338):
          - None  -> the AI could not be used (no key / client error / every chunk
                     failed). Caller may fall back to the rules parser.
          - []    -> the AI read the document and found NO defects. This is a real,
                     authoritative answer; the caller must NOT fall back.
          - [...] -> findings.

        Latency (v5.89.369): a prefetch started when the buyer attaches the
        report (see prefetch_inspection_findings) is awaited/reused instead of
        repeated, as is a concurrent read of the same text.
        """
        import os, copy
        from ai_json import compact_text

        # Strip NUL bytes and other control characters that break JSON/DB, and
        # layout padding that only costs tokens.
        text = compact_text(text.replace('\x00', ''))

        # v5.89.355: distinguish "no reader configured" from "the reader was
        # called and failed". Only the first may fall back to the keyword
        # parser (dev and test environments without a key). A failed call on a
        # configured system yields ZERO findings and a low-confidence report;
        # the keyword parser is the path that fabricated the Edgemont findings.
        self._last_ai_failure = None
        if not os.environ.get('ANTHROPIC_API_KEY'):
            self._last_ai_failure = 'no_key'
            return None

        key = _findings_key(text)
        fut, owner = _findings_claim(key)
        if not owner:
            # Another thread (an upload-time prefetch, or a concurrent run) is
            # reading this exact text. Wait for it rather than paying twice.
            try:
                cached = fut.result(timeout=_FINDINGS_WAIT_S)
            except Exception:
                cached = None
            if cached is not None:
                logging.info(f"🧠 AI parser: reused findings for this report ({len(cached)} findings)")
                return copy.deepcopy(cached)
            # The other read failed or timed out: read it ourselves, uncached.
            return self._ai_extract_findings_live(text)

        result = None
        try:
            result = self._ai_extract_findings_live(text)
        finally:
            _findings_settle(key, fut, result)
        return copy.deepcopy(result) if result is not None else None

    def _ai_extract_findings_live(self, text: str) -> Optional[List[InspectionFinding]]:
        """One read of `text` by the model. Chunks run in parallel: the wait is
        the slowest chunk, not the sum (each chunk is an output-bound call of up
        to 8,000 tokens, ~1 minute)."""
        try:
            import anthropic, os
            client = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))
        except Exception:
            self._last_ai_failure = 'no_key'
            return None

        chunks = self._split_for_ai(text)
        total = len(chunks)

        def _run(idx_chunk):
            idx, chunk = idx_chunk
            try:
                return self._ai_extract_chunk(client, chunk, idx, total)
            except Exception as e:
                logging.warning(f"🧠 AI parser: chunk {idx}/{total} raised {e}")
                return None

        if total == 1:
            parts = [_run((1, chunks[0]))]
        else:
            parts = list(_parallel_map(_run, list(enumerate(chunks, 1)),
                                       max_workers=min(total, self.AI_CHUNK_PARALLEL)))

        results: List[InspectionFinding] = []
        ok_chunks = 0
        for idx, part in enumerate(parts, 1):
            if part is None:
                logging.warning(f"🧠 AI parser: chunk {idx}/{total} failed")
                continue
            ok_chunks += 1
            results.extend(part)
        if ok_chunks == 0:
            self._last_ai_failure = 'call_failed'
            return None
        if ok_chunks < total:
            logging.warning(f"🧠 AI parser: only {ok_chunks}/{total} chunks read — "
                            f"findings may be incomplete (no rules fallback: it fabricates)")
        logging.info(f"🧠 AI document parsing: {len(results)} findings across {total} chunk(s)")
        return results

    def _ai_extract_chunk(self, client, text: str, chunk_idx: int = 1,
                          chunk_total: int = 1) -> Optional[List[InspectionFinding]]:
        """One Claude call over one chunk. None on failure, list on success."""
        import json

        chunk_note = ''
        if chunk_total > 1:
            chunk_note = (f"\n(This is part {chunk_idx} of {chunk_total} of the report. "
                          f"Extract only what appears in this part.)\n")

        prompt = f"""You are a home inspection report analyst. Read this inspection report and extract every genuine defect, problem, safety concern, and item the inspector actually flagged as deficient or needing repair.{chunk_note}

CRITICAL RULES:
- Extract ONLY actual problems and defects the inspector OBSERVED. Do NOT include positive observations, general descriptions, or normal conditions.
- A specific "recommend further evaluation by a specialist" IS a finding ONLY when the inspector observed a specific condition that prompted it (e.g. "cracking observed at the northeast corner; recommend evaluation by a structural engineer"). 
- Do NOT treat GENERIC LIABILITY BOILERPLATE as a finding. Standard disclaimers appear in nearly every report and flag nothing. Examples that are NOT findings: "This inspector is not a structural engineer; the client should have an engineer evaluate if any concern exists about future movement", "consult a specialist if you have concerns", "the inspector's liability is limited", "proper remediation is critical if mold is found". If the sentence would appear verbatim in a report on a flawless house, it is boilerplate, NOT a finding.
- A statement that a system is FINE is never a finding. "No indications of significant foundation movement were observed" means the foundation is SOUND — do not extract it, and never invert it into a concern.
- Accuracy over thoroughness: inventing a finding that isn't there is FAR WORSE than missing a borderline one. When a sentence is a disclaimer, a positive result, or ambiguous, LEAVE IT OUT. A buyer will negotiate against what you report; a fabricated finding destroys their credibility and yours.
- Photo descriptions like [PHOTO: ...] that show damage or defects should be captured as findings.

CATEGORIES (use exactly one):
foundation_structure, roof_exterior, plumbing, electrical, hvac_systems, environmental, legal_title, insurance_hoa, general
- foundation_structure is ONLY for the foundation, slab, piers, framing, load-bearing structure, or structural movement. Do NOT put insulation, interior finishes, appliances, fireplaces, irrigation, fences, or "other" items here.
- hvac_systems includes exhaust/ventilation fans and ductwork; plumbing includes irrigation/sprinkler lines, water heaters and gas piping.
- general is for anything that does not fit the other categories (attic insulation, appliances, fireplaces, interior doors/windows/finishes, garage door openers, etc.).

SEVERITY LEVELS:
critical = structural failure, active safety hazard, immediate action needed
major = significant defect, will worsen without repair, costly
moderate = needs repair but not urgent, standard maintenance issue
minor = cosmetic, low priority, monitoring sufficient

For each finding, return:
- category: one of the categories above
- severity: critical, major, moderate, or minor
- description: clear complete sentence describing the problem
- location: where in the property (if stated in the report)
- recommendation: what should be done (from the report or your assessment)
- safety_concern: true ONLY for immediate life-safety hazards (fire risk, electrocution, structural collapse, gas leak, fall hazard). Normal repair items are NOT safety concerns. Most findings should be false.
- requires_specialist: true ONLY when the inspector specifically recommends a licensed specialist beyond a general contractor (structural engineer, licensed electrician, environmental tester). Standard "recommend repair by qualified contractor" is NOT a specialist referral. Most findings should be false.
- source_quote: the exact words from the report (max 120 chars) that support this finding
- trade: the contractor a buyer would call, exactly one of:
  roof, exterior_walls_trim, gutters_drainage, windows_doors, attic_insulation, foundation_structure,
  plumbing, water_heater, sewer_septic, electrical, hvac, ventilation_fans, fireplace_chimney,
  appliances, interior_finishes, garage, irrigation_grounds, pool_spa, pest_wdi, environmental,
  safety_devices, permits_legal, other
  (caulking/siding/trim/brick/eave openings/vent escutcheons = exterior_walls_trim; attic insulation =
  attic_insulation; sprinkler or drip-line leaks = irrigation_grounds; bath/laundry exhaust fans =
  ventilation_fans; a fireplace that will not operate = fireplace_chimney.)

Respond with ONLY a JSON object: {{"findings": [...]}}

INSPECTION REPORT:
{text}"""

        import time
        t0 = time.time()

        def _track_parse_call(resp, ms):
            try:
                from ai_cost_tracker import track_ai_call
                track_ai_call(resp, 'document-parsing', ms)
            except Exception:
                pass
        
        try:
            # v5.89.355: through ai_json.call_ai_json. It retries once at a
            # higher ceiling on truncation (stop_reason max_tokens), repairs
            # salvageable JSON, records an AIParseEvent, and runs at
            # temperature 0 so the same document reads the same way across
            # the cache boundary. The previous raw json.loads on an 8,000-token
            # budget failed on issue-heavy reports, which sent them to the
            # keyword parser.
            from ai_json import call_ai_json
            res = call_ai_json(
                prompt,
                max_tokens=8000,
                max_tokens_ceiling=16000,
                temperature=0,
                model=SONNET,
                ai_client=client,
                endpoint='document-parsing',
                track=_track_parse_call,
            )
            latency = (time.time() - t0) * 1000
            if not res.ok or not isinstance(res.data, dict):
                logging.warning(f"🧠 AI parser: chunk {chunk_idx}/{chunk_total} unusable "
                                f"(ok={res.ok}, truncated={res.truncated}, err={res.error})")
                return None
            if res.truncated:
                logging.warning(f"🧠 AI parser: chunk {chunk_idx}/{chunk_total} hit the token ceiling; "
                                f"findings from this chunk may be incomplete")
            data = res.data
            findings_data = data.get('findings', [])
            
            results = []
            for f in findings_data:
                try:
                    # Map AI category to IssueCategory enum
                    cat_map = {
                        'foundation_structure': IssueCategory.FOUNDATION_STRUCTURE,
                        'foundation': IssueCategory.FOUNDATION_STRUCTURE,
                        'roof_exterior': IssueCategory.ROOF_EXTERIOR,
                        'roof': IssueCategory.ROOF_EXTERIOR,
                        'plumbing': IssueCategory.PLUMBING,
                        'electrical': IssueCategory.ELECTRICAL,
                        'hvac_systems': IssueCategory.HVAC,
                        'hvac': IssueCategory.HVAC,
                        'environmental': IssueCategory.ENVIRONMENTAL,
                        'water_damage': IssueCategory.ENVIRONMENTAL,
                        'pest': IssueCategory.ENVIRONMENTAL,
                        # v5.89.338: 'safety'/'general'/unknown used to map to
                        # FOUNDATION_STRUCTURE — the source of fabricated
                        # "Foundation & Structure · CRITICAL" lines. Now GENERAL.
                        'safety': IssueCategory.GENERAL,
                        'legal_title': IssueCategory.LEGAL_TITLE,
                        'insurance_hoa': IssueCategory.HOA,
                        'permits': IssueCategory.LEGAL_TITLE,
                        'general': IssueCategory.GENERAL,
                        'other': IssueCategory.GENERAL,
                        'interior': IssueCategory.GENERAL,
                        'appliances': IssueCategory.GENERAL,
                        'insulation': IssueCategory.GENERAL,
                    }
                    sev_map = {
                        'critical': Severity.CRITICAL,
                        'major': Severity.MAJOR,
                        'moderate': Severity.MODERATE,
                        'minor': Severity.MINOR,
                    }
                    
                    # v5.89.341: trade first. When the model names a trade, the risk
                    # category is DERIVED from it (one source of truth); the model's own
                    # category is only used when it gave no usable trade.
                    from trades import normalize_trade, trade_for_text, trade_category
                    _trade = normalize_trade(f.get('trade')) or trade_for_text(
                        f"{f.get('description') or ''} {f.get('location') or ''}")
                    if normalize_trade(f.get('trade')):
                        category = cat_map.get(trade_category(_trade), IssueCategory.GENERAL)
                    else:
                        category = cat_map.get(str(f.get('category') or 'general').strip().lower(),
                                               IssueCategory.GENERAL)
                    severity = sev_map.get(f.get('severity', 'moderate'), Severity.MODERATE)
                    
                    finding = InspectionFinding(
                        category=category,
                        severity=severity,
                        location=f.get('location', ''),
                        description=f.get('description', ''),
                        recommendation=f.get('recommendation', ''),
                        safety_concern=bool(f.get('safety_concern', False)),
                        requires_specialist=bool(f.get('requires_specialist', False)),
                        # v5.88.23: defensive — model JSON may return source_quote: null
                        raw_text=(f.get('source_quote') or '')[:200],
                        source_quote=(f.get('source_quote') or '')[:200],
                        confidence=0.90,  # AI-parsed findings start at high confidence
                        # v5.89.335: do NOT pre-stamp verified=True. Verification now
                        # happens for real in the provenance gate, which checks the quote
                        # against the actual document. Pre-stamping it True was the lie
                        # that let fabricated findings render as "verified".
                        verified=False,
                        source_document='inspection',
                        trade=_trade,
                    )
                    
                    if finding.description:
                        results.append(finding)
                except Exception:
                    continue
            
            logging.info(f"🧠 AI chunk {chunk_idx}/{chunk_total}: {len(results)} findings in {latency:.0f}ms")
            return results
            
        except Exception as e:
            status = getattr(e, 'status_code', None)
            if status in (429, 500, 503, 529):
                logging.warning(f"🧠 AI parser: Anthropic unavailable (status {status})")
            else:
                logging.warning(f"🧠 AI parser: {type(e).__name__}: {e}")
            return None
    
    def _merge_ai_and_rules(
        self,
        ai_findings: List[InspectionFinding],
        rules_findings: List[InspectionFinding],
    ) -> List[InspectionFinding]:
        """
        Merge AI and rules findings. AI is primary. Rules fill gaps.
        
        Strategy:
        1. Start with all AI findings (they understand context better)
        2. For each rules finding, check if AI already caught it
        3. If rules found something AI missed, add it (AI may have truncated the doc)
        4. If both found the same thing, keep AI version (better severity/description)
        """
        merged = list(ai_findings)
        added = 0
        
        for rf in rules_findings:
            rf_words = set(rf.description.lower().split())
            if len(rf_words) < 3:
                continue
            
            # Check if any AI finding overlaps
            is_duplicate = False
            for af in ai_findings:
                af_words = set(af.description.lower().split())
                if not af_words:
                    continue
                overlap = len(rf_words & af_words) / max(len(rf_words), len(af_words))
                
                # Also check category match
                cat_match = rf.category == af.category
                if overlap > 0.35 or (overlap > 0.2 and cat_match):
                    is_duplicate = True
                    break
            
            if not is_duplicate:
                # Rules caught something AI missed — add it
                rf.confidence = 0.70  # Lower confidence since AI didn't find it
                rf.confidence_explanation = "Found by rules engine only — AI did not flag this item"
                merged.append(rf)
                added += 1
        
        if added:
            logging.info(f"🔀 Rules added {added} findings that AI missed")
        
        return merged
    
    def _extract_problems(self, text: str) -> List[InspectionFinding]:
        """
        Extract ONLY actual problems from inspection text.
        This is the core of the new approach.
        
        v5.50.0: Now tracks page numbers for screenshot evidence feature.
        v5.59.58: Attaches [PHOTO:] descriptions to adjacent findings as evidence.
                   Photos attach to the PREVIOUS finding (the one they document).
        """
        problems = []
        
        # Split into sentences WITH page tracking
        sentences_with_pages = self._split_into_sentences_with_pages(text)
        
        for sentence, page_num in sentences_with_pages:
            # Check if this is a photo description from vision extraction
            stripped = sentence.strip()
            if stripped.startswith('[PHOTO:') and stripped.endswith(']'):
                # Attach to the most recent finding (photos follow their subject)
                if problems:
                    problems[-1].description = problems[-1].description + ' ' + stripped
                    problems[-1].raw_text = problems[-1].raw_text + ' ' + stripped
                continue
            
            # Skip if this is noise
            if self._is_noise(sentence):
                continue
            
            # Skip if this is a positive statement
            if self._is_positive(sentence):
                continue
            
            # Only process if it indicates a problem
            if self._indicates_problem(sentence):
                problem = self._create_finding_from_sentence(sentence, page_num)
                if problem:
                    problems.append(problem)
        
        # Deduplicate and clean
        problems = self._deduplicate_problems(problems)
        
        return problems
    
    def _split_into_sentences_with_pages(self, text: str) -> List[tuple]:
        """
        Split text into sentences while tracking page numbers.
        
        Returns list of tuples: [(sentence, page_num), ...]
        
        v5.50.0: Parses page markers inserted by PDF handler (e.g., "--- Page 5 ---")
        v5.51.0: Also recognizes "=== Page X ===" format from client-side extraction
        """
        import re
        
        # Replace tabs with spaces
        text = text.replace('\t', ' ')
        
        # Split on page markers first to track pages
        # Pattern matches both "--- Page X ---" and "=== Page X ===" variations
        page_pattern = re.compile(r'(?:---|\=\=\=)\s*Page\s*(\d+)\s*(?:---|\=\=\=)', re.IGNORECASE)
        
        # Split text by page markers, keeping track of page numbers
        parts = page_pattern.split(text)
        
        sentences_with_pages = []
        current_page = 1  # Default to page 1 if no markers found
        
        # parts alternates between: [text_before_first_marker, page_num, text, page_num, text, ...]
        for i, part in enumerate(parts):
            if i % 2 == 1:
                # This is a page number
                try:
                    current_page = int(part)
                except ValueError:
                    pass
            else:
                # This is text content - split into sentences
                lines = part.split('\n')
                
                for line in lines:
                    line = line.strip()
                    
                    # Skip empty lines
                    if not line:
                        continue
                    
                    # If line has periods, split on them too
                    if '.' in line:
                        sentence_parts = re.split(r'[.!?]\s+', line)
                        for sentence_part in sentence_parts:
                            sentence_part = sentence_part.strip()
                            if len(sentence_part) > 15:
                                sentences_with_pages.append((sentence_part, current_page))
                    else:
                        # No periods - treat whole line as sentence if long enough
                        if len(line) > 15:
                            sentences_with_pages.append((line, current_page))
        
        return sentences_with_pages
    
    def _split_into_sentences(self, text: str) -> List[str]:
        """Split text into sentences, handling special cases"""
        # Replace tabs with spaces
        text = text.replace('\t', ' ')
        
        # Split on BOTH newlines AND sentence boundaries
        # This handles both paragraph-style and bullet-point style content
        lines = text.split('\n')
        
        sentences = []
        for line in lines:
            line = line.strip()
            
            # Skip empty lines
            if not line:
                continue
            
            # If line has periods, split on them too
            if '.' in line:
                parts = re.split(r'[.!?]\s+', line)
                for part in parts:
                    part = part.strip()
                    if len(part) > 15:
                        sentences.append(part)
            else:
                # No periods - treat whole line as sentence if long enough
                if len(line) > 15:
                    sentences.append(line)
        
        return sentences
    
    def _is_noise(self, text: str) -> bool:
        """Check if text is noise (headers, photos, maintenance, boilerplate, etc)"""
        text_lower = text.lower()
        
        # Check regex patterns
        for pattern in self.noise_patterns:
            if pattern.search(text):
                return True
        
        # Too short
        if len(text) < 20:
            return True
        
        # All caps (likely header)
        if text.isupper() and len(text) < 50:
            return True
        
        # v5.59.24: Inspection report BOILERPLATE / TEMPLATE language
        # These are severity definitions, disclaimers, and instructional text — not findings
        boilerplate_patterns = [
            # Severity rating definitions ("Items that inevitably lead to...")
            r'items that (inevitably|may) lead to',
            r'adverse impact on the value',
            r'unreasonable risk.{0,20}(unsafe|to people|to property)',
            # Generic safety statements without specifics
            r'^this poses a safety hazard',
            # Report methodology meta-text
            r'will be called out in the report',
            r'will be (noted|documented|reported) (in|throughout)',
            r'are (noted|documented|reported) (in|throughout|elsewhere)',
            r'more serious .{0,30} will be',
            r'large amounts of .{0,20} will be',
            # v5.89.333: legal/contract disclaimers and the microbial/IAQ disclaimer that
            # were slipping through and being miscategorized (they contain "structural",
            # "critical", "remediation") into FOUNDATION·CRITICAL findings on 13180
            # Edgemont. These are contract boilerplate, never findings.
            r"inspector'?s?\s+liability\s+is\s+.{0,30}limited",
            r'liability\s+is\s+specifically\s+limited',
            r'conclusively\s+shown',
            r'proper\s+remediation\s+is\s+.{0,20}critical\s+for',
            r'client\s+agrees\s+to\s+.{0,40}(accept|waive|refund|settlement)',
            r'beyond\s+the\s+scope\s+of\s+this\s+inspection',
            r'if\s+its\s+existence\s+is\s+proven',
            # v5.89.338: the rules fallback still manufactured 15 "findings" out of the
            # 13180 Edgemont TREC boilerplate (consumer notice, purpose/limitations,
            # inspection agreement, arbitration, EIFS/microbial disclaimers). These
            # are the shapes that slipped through. A finding describes THIS house;
            # none of these do.
            r'\b(client|purchaser)\s+(understands|agrees|acknowledges|warrants|assumes|is\s+(urged|advised|further))',
            r'\bthe\s+inspector\s+(is\s+not|is\s+neither|shall|will|must|may|does\s+not|cannot|will\s+have\s+no)\b',
            r"\binspector'?s?\s+(liability|report\s+will|responsibility)\b",
            r'\b(trec|texas\s+real\s+estate\s+commission|standards?\s+of\s+practice|promulgated)\b',
            r'\b(warranty|warranties|guarantee|insurance\s+policy|disclaimer|arbitrat\w*|mediat\w*|attorney|lawsuit|severability|limitation\s+on\s+liability)\b',
            r'\b(fee\s+paid|refund\s+of\s+the\s+fee|amount\s+paid|attorney.?s\s+fees)\b',
            r'\b(each\s+year|every\s+year),?\s+\w+\s+(sustain|suffer)',
            r'\bexamples?\s+of\s+(such|these)\b',
            r'^\s*[•·\-*]\s',                      # bullet items in example/exclusion lists
            r'\bincluding\s+but\s+not\s+limited\s+to\b',
            r'\b(is|are)\s+(outside|beyond)\s+the\s+scope\b',
            r'\bnot\s+(required|obligated)\s+to\b',
            r'\b(may|can|could|might)\s+(lead|render|provide|result|cause|fail|crack|occur|be\s+(considered|found|discovered))\b',
            r'\bgeneral\s+deficiencies\s+include\b',
            r'\bmust\s+check\s+the\b',
            r'\bthis\s+(inspection|report)\s+(is|does|may|will|covers|addresses|helps)\b',
            r'\bthe\s+inspection\s+(is|does|may|will|shall|covers|addresses|helps|cannot)\b',
            r'\bfor\s+example\b',
            r'\bthe\s+decision\s+to\s+(correct|repair)\b',
            r'\bwill\s+not\s+be\s+operated\b',
            r'\b(any|all)\s+claims?\b',
            r'\bhereinafter|herein|thereto|there-to\b',
            r'\b(client|buyer|purchaser)\s+should\s+be\s+aware\b',
            r'\b(this|the)\s+limitation\s+(applies|is\s+binding)\b',
            r'\bfor\s+which\s+it\s+was\s+intended\b',
            r'\bcomponent\s+inspected\s+was\s+inoperable\b',
            r'\bexpressed\s+or\s+implied\b',
            r'\breport\s+will\s+(specifically\s+)?indicate\b',
            r'\brequired\s+of\s+inspectors\b',
            r'\blater\s+fail\s+or\s+malfunction\b',
            r'\bcondition\s+exists\s+that\s+adversely\b',
            r'\bunsuitable\s+installation\b',
            r'\b(functional|operational)\s+one\s+moment\b',
            r'\bflourish\s+in\s+environments\b',
            # Inspection access/limitation disclaimers
            r'not readily accessible',
            r'enter the attic or any',
            r'unable to (access|inspect|evaluate|observe)',
            r'was not (accessible|visible|available)',
            r'inaccessible (area|space|location)',
            r'in the inspector.s opinion.{0,20}(pose|safety)',
            r'could cause damage or.{0,15}in the inspector',
            # UI/navigation artifacts from digital reports
            r'click here to view',
            r'view on web',
            r'click to (view|see|open)',
            r'video \(click',
            # Report section number headers parsed as content
            r'^\d+\.\d+\.\d+\s+[A-Z]',
            # Educational/definitional text (not about this property)
            r'may seem like a minor',
            r'it is known as the',
            r'is known as',
            # Inspection exclusion disclaimers
            r'the inspection did not include',
            r'inspection (does|did) not (cover|include|address)',
            r'not (part|included) (of|in) (this|the) inspection',
            r'unless otherwise purchased',
            # Recommendation category headers
            r'^(prioritized observation|maintenance item|recommendation recommended)',
            # Generic component descriptions (not defects)
            r'^a functional component that',
            r'not operating as intended or defective$',
            # Educational/generic text explaining what COULD happen (not about THIS property)
            r'can sometimes have',
            r'pre-fab (fireplaces?|replaces)',
            r'thermal shock.{0,20}(cracking|leading)',
            r'^(extinguishing|putting out) ',
        ]
        for pattern in boilerplate_patterns:
            if re.search(pattern, text_lower):
                return True
        
        # Maintenance recommendations - not problems
        maintenance_phrases = [
            'continue monitoring', 'continue to monitor', 'monitor for',
            'maintain', 'keep', 'regular maintenance',
            'annual inspection', 'quarterly', 'seasonally',
            'budget for future', 'plan for', 'expect', 'consider budgeting'
        ]
        for phrase in maintenance_phrases:
            if phrase in text_lower:
                return True
        
        # Observations without problems - just noting something exists
        observation_phrases = [
            'observed', 'noted', 'present', 'installed', 'reviewed',
            'protection in', 'protection present',
            'slopes away', 'directing water away',
            'pest control', 'pest service',  # Having pest control is good!
            'inspection report', 'engineer report', 'specialist report'
        ]
        for phrase in observation_phrases:
            if phrase in text_lower and not any(problem in text_lower for problem in 
                ['damage', 'leak', 'crack', 'fail', 'broken', 'defect', 'hazard',
                 # v5.89.338: "lack of insulation ... that should have been installed"
                 # and "did not function" are findings even though they contain an
                 # observation word.
                 'lack of', 'missing', 'not function', 'inoperable', 'loose', 'improper']):
                return True
        
        return False
    
    def _is_positive(self, text: str) -> bool:
        """Check if text indicates everything is fine"""
        text_lower = text.lower()
        
        # Check explicit positive indicators
        for indicator in self.positive_indicators:
            if indicator in text_lower:
                return True
        
        # Additional positive patterns
        positive_patterns = [
            r'\bno\s+(visible|apparent|signs?|evidence)\s+of',  # "no signs of damage"
            # v5.89.333: broaden to catch clean structural statements that were slipping
            # through and being fabricated into critical foundation findings. Covers
            # "No indications of significant foundation movement were observed" (the
            # exact 13180 Edgemont miss — "movement" wasn't in the negation vocabulary).
            r'\bno\s+(indication|indications|significant|noticeable)\b',  # "no indications of..."
            r'\bno\s+(?:\w+\s+){0,3}(movement|settlement|deflection|deterioration)\b',
            r'\bnone\s+observed',  # "none observed"
            r'- clear\b',  # "report - clear"
            r'\bclear\s*$',  # ends with "clear"
            r'normal\s+wear',  # "normal wear"
            r'typical\s+for\s+age',  # "typical for age"
        ]
        for pattern in positive_patterns:
            if re.search(pattern, text_lower):
                return True
        
        return False
    
    def _indicates_problem(self, text: str) -> bool:
        """Check if text indicates an actual problem"""
        text_lower = text.lower()
        
        # CRITICAL: Expanded negation detection
        # Must catch all variations: "no X", "not X", "without X", "no broken/missing/damaged"
        negation_patterns = [
            r'\bno\s+(?:visible|apparent|signs?|evidence|indication)?\s*(?:of\s+)?(?:\w+\s+){0,3}(crack|damage|leak|issue|problem|concern|defect|deterioration|rot|missing|fail|broken|loose|burn|stain|corros|movement|deficien|malfunction|inoperab|settl)',
            r'\bnot?\s+(?:\w+\s+){0,2}(crack|damage|leak|issue|problem|concern|defect|deterioration|rot|missing|fail|broken|loose|burn|stain|corros|movement|deficien|malfunction|inoperab|settl)',
            r'\bwithout\s+(?:any\s+)?(?:\w+\s+){0,2}(crack|damage|leak|issue|problem|concern|defect|deterioration|rot|missing|fail|broken|loose|burn|stain|corros|movement|deficien|malfunction|inoperab|settl)',
            r'\bno\s+(broken|missing|damaged|cracked|leaking|failed|defective)',  # Direct: "no broken"
            r'\bnone\s+(?:observed|noted|found|detected|identified)',  # "none observed"
        ]
        
        for pattern in negation_patterns:
            if re.search(pattern, text_lower):
                return False  # Negation detected - NOT a problem
        
        # Now check for problem indicators with WORD BOUNDARIES
        # This prevents "burn" from matching "burner"
        # v5.89.338: "12\" loose-fill insulation" is a spec line, not a loose part
        text_lower = re.sub(r'\bloose-fill\b', 'loosefill', text_lower)
        for indicator in self.problem_indicators:
            # Create pattern with word boundaries for single words
            # For multi-word phrases, match them as-is
            if ' ' in indicator:
                # Multi-word phrase - match exactly
                if indicator in text_lower:
                    return True
            else:
                # Single word - use word boundaries
                pattern = r'\b' + re.escape(indicator) + r'\b'
                if re.search(pattern, text_lower):
                    return True
        
        return False
    
    def _create_finding_from_sentence(self, sentence: str, page_num: int = None) -> Optional[InspectionFinding]:
        """
        Create a finding from a problem-indicating sentence.
        
        Args:
            sentence: The text containing the problem
            page_num: Page number where this was found (v5.50.0 - for screenshot evidence)
        """
        
        # Determine category
        category = self._categorize_text(sentence)
        
        # Determine severity
        severity = self._determine_severity(sentence)
        
        # Extract costs if present
        cost_low, cost_high = self._extract_costs(sentence)
        
        # Extract location if present
        location = self._extract_location(sentence)
        
        # Generate description (use the sentence itself, cleaned)
        description = self._clean_description(sentence)
        
        # Check for safety concern
        safety_concern = any(word in sentence.lower() for word in 
                           ['hazard', 'dangerous', 'unsafe', 'safety'])
        
        # Check if specialist needed
        requires_specialist = any(phrase in sentence.lower() for phrase in 
                                ['specialist', 'engineer', 'professional evaluation',
                                 'further evaluation', 'recommend assessment'])
        
        from trades import trade_for_text
        return InspectionFinding(
            category=category,
            severity=severity,
            location=location or "Not specified",
            description=description,
            trade=trade_for_text(sentence),  # v5.89.341
            recommendation="",  # We'll extract this separately if needed
            estimated_cost_low=cost_low,
            estimated_cost_high=cost_high,
            safety_concern=safety_concern,
            requires_specialist=requires_specialist,
            raw_text=sentence,
            # SOURCE TRACKING (v5.50.0)
            source_page=page_num,
            source_document='inspection',
            source_quote=sentence[:200] if len(sentence) > 200 else sentence,  # Store quote for highlighting
            # COST SOURCE (v5.55.8) - True if we extracted cost from document text
            cost_from_document=(cost_low is not None)
        )
    
    def _categorize_text(self, text: str) -> IssueCategory:
        """Determine category from text content"""
        text_lower = text.lower()

        # v5.89.338: whole-word matching. The old substring test filed anything
        # containing "ac" (adjACent, ACcess, crACk) under HVAC, anything with
        # "water" (water heater vent escutcheon) under plumbing, and EVERYTHING
        # else under FOUNDATION_STRUCTURE by default. Unmatched text is now GENERAL.
        def has(*words):
            return any(re.search(r'\b' + re.escape(w) + r's?\b', text_lower) for w in words)

        # Foundation/structure — only genuinely structural language
        if has('foundation', 'structural', 'beam', 'joist', 'slab', 'pier', 'footing',
               'settlement', 'load bearing', 'load-bearing', 'rafter', 'truss'):
            return IssueCategory.FOUNDATION_STRUCTURE

        # Roof/exterior
        elif has('roof', 'shingle', 'gutter', 'siding', 'exterior', 'flashing', 'soffit',
                 'fascia', 'downspout', 'eave', 'chimney', 'brick', 'stucco', 'caulk'):
            return IssueCategory.ROOF_EXTERIOR

        # Plumbing (note: "water heater" is plumbing; a bare "water" is not enough)
        elif has('plumbing', 'pipe', 'piping', 'drain', 'sewer', 'water heater', 'faucet',
                 'toilet', 'sink', 'shower', 'bathtub', 'tub', 'supply line', 'valve',
                 'water pressure', 'sprinkler', 'irrigation', 'drip tubing', 'hose bib'):
            return IssueCategory.PLUMBING

        # Electrical
        elif has('electrical', 'wiring', 'panel', 'outlet', 'receptacle', 'circuit',
                 'breaker', 'gfci', 'afci', 'grounding', 'smoke alarm', 'smoke detector'):
            return IssueCategory.ELECTRICAL

        # HVAC
        elif has('hvac', 'heating', 'cooling', 'furnace', 'a/c', 'air conditioner',
                 'air conditioning', 'condenser', 'duct', 'ductwork', 'thermostat',
                 'heat pump', 'refrigerant', 'exhaust fan', 'ventilation'):
            return IssueCategory.HVAC

        # Environmental
        elif has('mold', 'mildew', 'pest', 'termite', 'radon', 'asbestos', 'lead paint',
                 'rodent', 'infestation'):
            return IssueCategory.ENVIRONMENTAL

        else:
            return IssueCategory.GENERAL

    def _determine_severity(self, text: str) -> Severity:
        """Determine severity from text"""
        text_lower = text.lower()
        
        # Check each severity level
        for severity, keywords in self.severity_keywords.items():
            for keyword in keywords:
                if keyword in text_lower:
                    return severity
        
        # Default based on problem indicators
        if any(word in text_lower for word in ['damage', 'leak', 'crack', 'fail']):
            return Severity.MODERATE
        else:
            return Severity.MINOR
    
    def _extract_costs(self, text: str) -> Tuple[Optional[float], Optional[float]]:
        """Extract cost range from text"""
        match = self.cost_pattern.search(text)
        if match:
            try:
                low = float(match.group(1).replace(',', ''))
                high = float(match.group(2).replace(',', ''))
                return (low, high)
            except Exception:
                pass
        
        return (None, None)
    
    def _extract_location(self, text: str) -> Optional[str]:
        """Extract location from text"""
        # Look for "in/at/on [location]"
        pattern = r'(?:in|at|on)\s+(?:the\s+)?([a-zA-Z\s]+(?:room|bath|bedroom|kitchen|basement|attic|garage))'
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return None
    
    def _clean_description(self, text: str) -> str:
        """
        Clean up description text — ensures complete, professional sentences.
        v5.59.26: NEVER truncate with '...' — always end at a sentence boundary.
        Every description we produce must read as a complete statement.
        """
        # Remove severity keywords at start
        text = re.sub(r'^(CRITICAL|MAJOR|MODERATE|MINOR)[\s:-]*', '', text, flags=re.IGNORECASE)
        
        # Clean up common OCR/parsing artifacts
        text = re.sub(r'\s+', ' ', text)  # Multiple spaces to single
        text = text.strip()
        
        # Ensure the text ends as a complete sentence
        if len(text) > 300:
            # Find the last complete sentence within 300 chars
            for end_char in ['. ', '! ', '? ']:
                last_break = text[:300].rfind(end_char)
                if last_break > 40:
                    return text[:last_break + 1].strip()
            
            # No sentence break found — find the last clause boundary and add a period
            for delimiter in [', ', '; ', ' - ', ' and ', ' or ']:
                last_break = text[:300].rfind(delimiter)
                if last_break > 40:
                    fragment = text[:last_break].strip()
                    # Make sure it doesn't end with a conjunction or preposition
                    if not fragment.lower().endswith((' and', ' or', ' but', ' the', ' a', ' an', ' of', ' in', ' to', ' for', ' with')):
                        if not fragment.endswith('.'):
                            fragment += '.'
                        return fragment
            
            # Last resort: find last word boundary and end cleanly
            last_space = text[:300].rfind(' ')
            if last_space > 40:
                fragment = text[:last_space].strip()
                if not fragment.endswith('.'):
                    fragment += '.'
                return fragment
        
        # Ensure text ends with proper punctuation
        if text and not text[-1] in '.!?':
            text = text + '.'
        
        return text.strip()
    
    def _deduplicate_problems(self, problems: List[InspectionFinding]) -> List[InspectionFinding]:
        """Remove duplicate problems"""
        seen = set()
        unique = []
        
        for problem in problems:
            # Create a fingerprint
            fingerprint = f"{problem.category.value}_{problem.description[:50]}"
            if fingerprint not in seen:
                seen.add(fingerprint)
                unique.append(problem)
        
        return unique
    
    def _extract_address(self, text: str) -> Optional[str]:
        """Extract property address from text"""
        # Look for Address: or Property:
        pattern = r'(?:Address|Property):\s*([^\n]+)'
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return None
    
    def parse_seller_disclosure(
        self, 
        pdf_text: str, 
        property_address: str = None
    ) -> PropertyDocument:
        """Parse seller disclosure - simplified approach"""
        
        if not property_address:
            property_address = self._extract_address(pdf_text)
        
        doc = PropertyDocument(
            property_address=property_address or "Unknown",
            document_type="seller_disclosure",
            parse_date=datetime.now(),
            content=pdf_text
        )
        
        # Extract disclosure items
        doc.disclosure_items = self._extract_disclosures(pdf_text)
        
        logging.info(f"📋 Extracted {len(doc.disclosure_items)} disclosure items:")
        for item in doc.disclosure_items[:5]:  # Show first 5
            logging.info(f"  • {item.category}: {item.question[:50]}... | disclosed={item.disclosed}")
        
        return doc
    
    def _extract_disclosures(self, text: str) -> List[DisclosureItem]:
        """
        Extract disclosure items from seller disclosure.
        
        v5.50.0: Now tracks page numbers for screenshot evidence feature.
        """
        items = []
        
        # Split text by page markers to track page numbers
        # v5.51.0: Matches both "--- Page X ---" and "=== Page X ===" formats
        page_pattern = re.compile(r'(?:---|\=\=\=)\s*Page\s*(\d+)\s*(?:---|\=\=\=)', re.IGNORECASE)
        parts = page_pattern.split(text)
        
        # Process each page section
        current_page = 1
        
        for i, part in enumerate(parts):
            if i % 2 == 1:
                # This is a page number
                try:
                    current_page = int(part)
                except ValueError:
                    pass
            else:
                # This is text content - extract disclosures
                page_items = self._extract_disclosures_from_text(part, current_page)
                items.extend(page_items)
        
        # Deduplicate: collapse items from same category with overlapping text
        # Priority: keep items with longer questions (more context) and correct Yes/No parsing
        from collections import defaultdict as _dedup_dd
        by_category = _dedup_dd(list)
        for item in items:
            by_category[item.category].append(item)
        
        deduped = []
        for category, cat_items in by_category.items():
            if len(cat_items) == 1:
                deduped.append(cat_items[0])
                continue
            
            # Within same category, remove items whose question is a substring of another
            # or that share >70% of words with another item
            kept = []
            for item in cat_items:
                is_subset = False
                q_lower = item.question.strip().lower()
                q_words = set(q_lower.split())
                
                for other in cat_items:
                    if other is item:
                        continue
                    o_lower = other.question.strip().lower()
                    o_words = set(o_lower.split())
                    
                    # Skip if this question is a prefix/substring of a longer one
                    if q_lower in o_lower and len(q_lower) < len(o_lower):
                        is_subset = True
                        break
                    
                    # Skip if >70% word overlap with a longer question
                    if q_words and o_words:
                        overlap = len(q_words & o_words) / len(q_words)
                        if overlap > 0.7 and len(q_lower) < len(o_lower):
                            is_subset = True
                            break
                
                if not is_subset:
                    kept.append(item)
            
            deduped.extend(kept if kept else [cat_items[0]])
        
        return deduped
    
    def _extract_disclosures_from_text(self, text: str, page_num: int = None) -> List[DisclosureItem]:
        """
        Extract disclosure items from a single page of text.
        
        Args:
            text: The text content to parse
            page_num: Page number for source tracking
        """
        items = []

        # Collapse layout padding first. Server-extracted text (pdfplumber layout
        # mode) pads lines with long runs of spaces, and the Format 2 patterns
        # below start with ([^\[\n]+)\s* -- two pieces that can both match a
        # space -- so each padding run backtracks quadratically (~0.6s per
        # pattern on a 44-page report even with the run-start scan). Words,
        # line breaks and page markers are unchanged.
        text = re.sub(r'[ \t\u00a0]+', ' ', text or '')

        # Look for checkbox patterns - MULTIPLE FORMATS
        # Formats 1 & 2 are scanned with _finditer_from_run_starts (linear time,
        # identical matches to re.finditer) -- see its docstring.

        # Format 1: Question [X] Yes [ ] No or [ ] Yes [X] No (traditional)
        yes_pattern1 = r'([^\[\n]+)[\[\(]([Xx✓✔])[\]\)]\s*(?:Yes|Y)\s*[\[\(]\s*[\]\)]\s*(?:No|N)'
        no_pattern1 = r'([^\[\n]+)[\[\(]\s*[\]\)]\s*(?:Yes|Y)\s*[\[\(]([Xx✓✔])[\]\)]\s*(?:No|N)'
        
        # Format 2: Question Yes [X] No [ ] or Yes [ ] No [X] (reverse order)
        yes_pattern2 = r'([^\[\n]+)\s*(?:Yes|Y)\s*[\[\(]([Xx✓✔])[\]\)]\s*(?:No|N)\s*[\[\(]\s*[\]\)]'
        no_pattern2 = r'([^\[\n]+)\s*(?:Yes|Y)\s*[\[\(]\s*[\]\)]\s*(?:No|N)\s*[\[\(]([Xx✓✔])[\]\)]'
        
        # Format 3: [X] Question (checked = yes)
        checked_question = r'[\[\(]([Xx✓✔])[\]\)]\s*([^\[\n]{15,}?)(?=\[|\n|$)'
        
        # Format 4: [ ] Question (unchecked = no)
        unchecked_question = r'[\[\(]\s*[\]\)]\s*([^\[\n]{15,}?)(?=\[|\n|$)'
        
        # Extract Format 1 & 2 (Yes/No pairs)
        for pattern in [yes_pattern1, yes_pattern2]:
            for match in _finditer_from_run_starts(pattern, text):
                question = match.group(1).strip()
                if len(question) > 15:
                    items.append(DisclosureItem(
                        category=self._categorize_disclosure(question),
                        question=question,
                        disclosed=True,
                        raw_text=match.group(0),
                        source_page=page_num,
                        source_quote=match.group(0)[:200] if len(match.group(0)) > 200 else match.group(0)
                    ))
        
        for pattern in [no_pattern1, no_pattern2]:
            for match in _finditer_from_run_starts(pattern, text):
                question = match.group(1).strip()
                if len(question) > 15:
                    items.append(DisclosureItem(
                        category=self._categorize_disclosure(question),
                        question=question,
                        disclosed=False,
                        raw_text=match.group(0),
                        source_page=page_num,
                        source_quote=match.group(0)[:200] if len(match.group(0)) > 200 else match.group(0)
                    ))
        
        # If we found very few items with traditional patterns, try standalone checkboxes
        if len(items) < 5:
            logging.info(f"⚠️ Only found {len(items)} disclosure items with traditional patterns, trying standalone checkboxes")
            
            # Track already-extracted items to avoid duplicates
            existing_questions = set(item.question.strip().lower()[:50] for item in items)
            
            # Try to extract from full text by looking for property-related questions
            # Split by lines and look for Yes/No indicators
            lines = text.split('\n')
            for i, line in enumerate(lines):
                line = line.strip()
                if len(line) < 20:
                    continue
                    
                # Check for Yes/No keywords
                has_yes = bool(re.search(r'\b(?:Yes|Y)\b', line, re.IGNORECASE))
                has_no = bool(re.search(r'\b(?:No|N)\b', line, re.IGNORECASE))
                # FIX: Check for Yes/No BEFORE the checkbox mark, not after
                # "Yes (X)" means Yes is checked, "No (X)" means No is checked
                has_checkbox_yes = bool(re.search(r'(?:Yes|Y)\s*[\[\(][Xx✓✔][\]\)]', line, re.IGNORECASE))
                has_checkbox_no = bool(re.search(r'(?:No|N)\s*[\[\(][Xx✓✔][\]\)]', line, re.IGNORECASE))
                
                # Check if line is property-related question
                is_question = any(word in line.lower() for word in [
                    'foundation', 'roof', 'plumbing', 'electrical', 'hvac', 
                    'structural', 'damage', 'repair', 'issue', 'defect',
                    'leak', 'crack', 'system', 'condition', 'problem'
                ])
                
                if is_question and (has_yes or has_no):
                    # Determine if disclosed — prefer checkbox mark over word presence
                    # v5.89.354: tri-state. A row that shows both labels (the
                    # printed "Yes No" of an unanswered question) or neither mark
                    # is None, not False. False used to mean "seller said No" and
                    # became a contradiction against any matching finding.
                    if has_checkbox_yes and not has_checkbox_no:
                        disclosed = True
                    elif has_checkbox_no and not has_checkbox_yes:
                        disclosed = False
                    elif has_yes and not has_no:
                        disclosed = True
                    elif has_no and not has_yes:
                        disclosed = False
                    else:
                        disclosed = None
                    
                    # Skip if this line was already captured by regex patterns
                    line_key = line.strip().lower()[:50]
                    if line_key in existing_questions:
                        continue
                    existing_questions.add(line_key)
                    
                    items.append(DisclosureItem(
                        category=self._categorize_disclosure(line),
                        question=line,
                        disclosed=disclosed,
                        raw_text=line,
                        source_page=page_num,
                        source_quote=line[:200] if len(line) > 200 else line
                    ))
            
            logging.info(f"✅ After fallback extraction: {len(items)} total disclosure items")
        
        return items
    
    def _categorize_disclosure(self, text: str) -> str:
        """Categorize disclosure item"""
        text_lower = text.lower()
        
        if any(word in text_lower for word in ['foundation', 'structural']):
            return 'foundation'
        elif any(word in text_lower for word in ['roof', 'exterior']):
            return 'roof'
        elif any(word in text_lower for word in ['plumbing', 'water', 'sewer']):
            return 'plumbing'
        elif any(word in text_lower for word in ['electrical', 'wiring']):
            return 'electrical'
        elif any(word in text_lower for word in ['heating', 'cooling', 'hvac']):
            return 'hvac'
        else:
            return 'other'


# Test the new parser
if __name__ == "__main__":
    import PyPDF2
    
    parser = DocumentParser()
    
    # Load test PDF
    pdf_path = '/mnt/user-data/outputs/4578_Maplewood_Sunnyvale_Inspection.pdf'
    
    with open(pdf_path, 'rb') as file:
        pdf = PyPDF2.PdfReader(file)
        text = ''
        for page in pdf.pages:
            text += page.extract_text()
    
    print("=" * 80)
    print("TESTING NEW PARSER")
    print("=" * 80)
    
    doc = parser.parse_inspection_report(text, "4578 Maplewood Lane")
    
    print(f"\nTOTAL FINDINGS EXTRACTED: {len(doc.inspection_findings)}")
    print("=" * 80)
    
    if len(doc.inspection_findings) == 0:
        print("\n✅ SUCCESS: No fake findings created from good property!")
    else:
        print(f"\n⚠️ Found {len(doc.inspection_findings)} problems:")
        for i, finding in enumerate(doc.inspection_findings, 1):
            print(f"\n{i}. {finding.description}")
            print(f"   Category: {finding.category.value}")
            print(f"   Severity: {finding.severity.value}")
            if finding.estimated_cost_low:
                print(f"   Cost: ${finding.estimated_cost_low:,.0f} - ${finding.estimated_cost_high:,.0f}")
