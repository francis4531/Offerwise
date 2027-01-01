"""
OfferWise Analysis Routes Blueprint
Extracted from app.py v5.74.47 for architecture cleanup.
"""

import os
import json
import logging
import base64
from datetime import datetime
import time
from flask import Blueprint, request, jsonify, url_for, current_app
from flask_login import current_user
from models import db, User, Property, Document, Analysis, ConsentRecord
from blueprint_helpers import DeferredDecorator, make_deferred_limiter
from security import validate_origin
from risk_scoring_model import BuyerProfile
from analysis_cache import AnalysisCache
from confidence_scorer import ConfidenceScorer
from property_research_agent import PropertyResearchAgent
from validation import validate_analysis_output, ValidationError
from email_service import send_analysis_complete

logger = logging.getLogger(__name__)

analysis_bp = Blueprint('analysis', __name__)

def compute_input_confidence(has_disclosure, has_inspection,
                             disclosure_text, inspection_text):
    """Input-quality gate (v5.89.269): if a document was provided but couldn't be
    read (garbled OCR / near-empty extraction), the findings and the offer built on
    it are unreliable. Returns (low_confidence: bool, reasons: list[str]). Same
    philosophy as the AVM gate — surface the failure, never let it pass as a
    defensible number. Single source so it's unit-testable."""
    from pdf_handler import is_meaningful_extraction
    reasons = []
    if has_inspection:
        ok, _ = is_meaningful_extraction(inspection_text or "")
        if not ok:
            reasons.append(
                "We couldn't reliably read your inspection report — the text came "
                "through garbled or nearly empty, so the repair and risk findings "
                "below may be incomplete or wrong.")
    if has_disclosure:
        ok, _ = is_meaningful_extraction(disclosure_text or "")
        if not ok:
            reasons.append(
                "We couldn't reliably read the seller's disclosure — the "
                "cross-reference against the inspection may be incomplete.")
    return bool(reasons), reasons


def detect_and_flag_special_properties(result_dict, disclosure_text, inspection_text):
    from app import detect_and_flag_special_properties as _fn
    return _fn(result_dict, disclosure_text, inspection_text)

_admin_required_ref = [None]
_api_admin_required_ref = [None]
_api_login_required_ref = [None]
_dev_only_gate_ref = [None]
_limiter_ref = [None]

_admin_required = DeferredDecorator(lambda: _admin_required_ref[0])
_api_admin_required = DeferredDecorator(lambda: _api_admin_required_ref[0])
_api_login_required = DeferredDecorator(lambda: _api_login_required_ref[0])
_dev_only_gate = DeferredDecorator(lambda: _dev_only_gate_ref[0])
_limiter = make_deferred_limiter(lambda: _limiter_ref[0])


# App-level singletons injected by init
_app_refs = {}

def init_analysis_blueprint(app, admin_required_fn, api_admin_required_fn,
                       api_login_required_fn, dev_only_gate_fn, limiter, **extras):
    _admin_required_ref[0] = admin_required_fn
    _api_admin_required_ref[0] = api_admin_required_fn
    _api_login_required_ref[0] = api_login_required_fn
    _dev_only_gate_ref[0] = dev_only_gate_fn
    _limiter_ref[0] = limiter
    # Store app-level singletons for use by route handlers
    _app_refs.update(extras)
    app.register_blueprint(analysis_bp)
    logger.info("✅ Analysis Routes blueprint registered")


def _get(key):
    """Get an app-level singleton injected at init time."""
    return _app_refs.get(key)




# ═══════════════════════════════════════════════════════════════════════════════
# SCREENSHOT EVIDENCE API - REMOVED (v5.51.2)
# ═══════════════════════════════════════════════════════════════════════════════
# These server-side endpoints were removed to maintain our privacy promise:
# "PDFs are parsed directly in your browser - we never receive, store, or 
#  have access to your PDF files."
#
# Screenshots are now rendered CLIENT-SIDE using PDF.js in the browser.
# The PDF never leaves the user's device.
# ═══════════════════════════════════════════════════════════════════════════════

@analysis_bp.route('/api/upload-pdf', methods=['POST', 'OPTIONS'])
@_api_login_required  # Use API-friendly decorator
@_limiter.limit("30 per hour")  # SECURITY: Max 30 uploads per hour per user
def upload_pdf():
    """Upload PDF and queue for async processing"""
    if request.method == 'OPTIONS':
        return jsonify({'success': True})
    
    try:
        logger.info("📤 PDF upload started (async mode)")
        data = request.get_json(silent=True) or {}
        pdf_base64 = data.get('pdf_base64', '')
        filename = data.get('filename', 'document.pdf')
        
        # Remove data URL prefix if present
        if ',' in pdf_base64:
            pdf_base64 = pdf_base64.split(',')[1]
        
        # SECURITY: Validate size BEFORE decoding
        if len(pdf_base64) > 20_971_520:  # 20MB base64 = ~15MB actual
            return jsonify({'error': 'File too large (max 15MB)'}), 413
        
        # Decode PDF
        logger.info(f"Decoding PDF (base64 length: {len(pdf_base64)})")
        try:
            pdf_bytes = base64.b64decode(pdf_base64)
        except Exception as e:
            logger.error(f"Base64 decode failed: {e}")
            return jsonify({'error': 'Invalid file encoding'}), 400
        
        logger.info(f"PDF decoded: {len(pdf_bytes)} bytes ({len(pdf_bytes)/1024/1024:.2f} MB)")
        
        # SECURITY: Validate it's actually a PDF (check magic bytes)
        if not pdf_bytes.startswith(b'%PDF-'):
            logger.error("File is not a valid PDF (wrong magic bytes)")
            return jsonify({'error': 'Invalid PDF file'}), 400
        
        # SECURITY: Validate size after decoding too
        if len(pdf_bytes) > 15_728_640:  # 15MB
            return jsonify({'error': 'File too large (max 15MB)'}), 413
        
        # Create job
        job_id = _get('job_manager').create_job(
            user_id=current_user.id,
            filename=filename,
            pdf_bytes=pdf_bytes
        )
        
        logger.info(f"✅ Job {job_id} created for user {current_user.id}: {filename}")
        
        # Queue for async processing
        _get('pdf_worker').process_pdf_async(job_id)
        
        # Return immediately!
        # CRITICAL: Don't include page_count at all until processing completes
        return jsonify({
            'success': True,
            'job_id': job_id,
            'status': 'processing',
            'message': 'Upload complete! Processing document...',
            'poll_url': f'/api/jobs/{job_id}',
            'async': True,
            'processing': True
            # NO page_count field at all!
        })
        
    except Exception as e:
        logger.error(f"Upload error: {e}", exc_info=True)
        return jsonify({'error': 'Upload failed', 'message': 'An internal error occurred. Please try again.'}), 500



@analysis_bp.route('/api/jobs/<job_id>', methods=['GET'])
@_api_login_required  # Use API-friendly decorator
@_limiter.limit("100 per minute")  # Allow frequent polling
def get_job_status(job_id):
    """Get status of PDF processing job"""
    try:
        job = _get('job_manager').get_job(job_id)
        
        if not job:
            return jsonify({'error': 'Job not found', 'status': 'error'}), 404
        
        # SECURITY: Only owner can check job status
        if job.user_id != current_user.id:
            logger.warning(f"🚫 User {current_user.id} tried to access job {job_id} owned by user {job.user_id}")
            return jsonify({'error': 'Unauthorized', 'status': 'error'}), 403
        
        # Check if job is taking too long (> 10 minutes = 600 seconds)
        if job.status == 'processing':
            from datetime import datetime
            elapsed = (datetime.now() - job.created_at).total_seconds()
            if elapsed > 600:
                logger.error(f"⏰ Job {job_id} has been processing for {elapsed:.0f}s - marking as failed")
                job.status = 'failed'
                job.error = 'Processing timeout - job took longer than 10 minutes'
                _get('job_manager').update_job(job_id, status='failed', error=job.error)
        
        # Return job status as dict
        return jsonify(job.to_dict())
        
    except Exception as e:
        logger.error(f"Error getting job status for {job_id}: {e}", exc_info=True)
        # Always return JSON, even on error
        return jsonify({
            'error': 'Failed to get job status',
            'status': 'error',
            'message': 'An internal error occurred. Please try again.'
        }), 500



# ── Async analysis (v5.89.268) ────────────────────────────────────────────────
# /api/analyze runs the full pipeline synchronously and can exceed Cloudflare's
# ~100s origin timeout — the browser then sees "Analysis failed: Failed to fetch"
# even though the server FINISHED, persisted the Analysis, and emailed "Your
# Analysis is Ready". Same class of bug as the QA runner. Fix: /api/analyze/async
# kicks the UNCHANGED /api/analyze off as a background job (via test_client, so the
# 1500-line endpoint isn't touched), authenticated as the user, and returns a
# job_id in ms; the frontend polls /api/analyze/status/<id>. Idempotent by
# (user, property, docs) so a retry / refresh returns the SAME job instead of
# launching a duplicate run (which is what produced the double-analyses in the logs).
import uuid as _an_uuid
import threading as _an_threading
from concurrent.futures import ThreadPoolExecutor as _AnExecutor

_ANALYSIS_JOBS = {}
_ANALYSIS_LOCK = _an_threading.Lock()
_ANALYSIS_POOL = _AnExecutor(max_workers=2)
_ANALYSIS_TTL = 1800          # keep finished jobs 30 min for polling
_ANALYSIS_DEDUP_WINDOW = 90   # a finished job dedups repeat submits for 90s


def _analysis_idem_key(user_id, data):
    d = data if isinstance(data, dict) else {}
    return '|'.join([
        str(user_id),
        str(d.get('property_address') or '').strip().lower(),
        str(d.get('property_price') or ''),
        str(d.get('job_id') or ''),          # the uploaded-docs job id, when present
    ])


def _analysis_cleanup():
    cutoff = time.time() - _ANALYSIS_TTL
    with _ANALYSIS_LOCK:
        for k in [k for k, v in _ANALYSIS_JOBS.items() if v.get('started', 0) < cutoff]:
            _ANALYSIS_JOBS.pop(k, None)


def _report_stage(job_id, user_id, stage, message, pct):
    """Record the real stage of a running analysis on its async job, so the
    buyer's progress bar shows what is actually happening (v5.89.370). Only the
    job's own user can move it; unknown/finished jobs are ignored."""
    if not job_id:
        return
    with _ANALYSIS_LOCK:
        j = _ANALYSIS_JOBS.get(job_id)
        if not j or j.get('user_id') != user_id or j.get('status') != 'running':
            return
        if int(pct) < int(j.get('pct') or 0):
            return                      # never move the bar backwards
        j.update(stage=stage, message=message, pct=int(pct))


@analysis_bp.route('/api/analyze/prefetch', methods=['POST'])
@_api_login_required
@validate_origin
@_limiter.limit("30 per hour")
def analyze_prefetch():
    """Start reading the inspection report as soon as the buyer attaches it.

    The model's read of the report is the slowest step of an analysis. The
    browser calls this the moment the inspection text is extracted, so the read
    usually finishes while the buyer enters the address and price; /api/analyze
    then reuses it (document_parser keys it by a hash of the identical text).
    Same text the buyer is about to submit, same gate as /api/analyze: only
    users who could run an analysis now (credits > 0). Fire-and-forget."""
    if (current_user.analysis_credits or 0) <= 0:
        return jsonify({'started': False, 'reason': 'no_credits'}), 202
    data = request.get_json(silent=True) or {}
    text = data.get('inspection_report_text') or ''
    if not isinstance(text, str) or len(text) > 2_000_000:
        return jsonify({'started': False, 'reason': 'invalid'}), 400
    from document_parser import prefetch_inspection_findings
    started = prefetch_inspection_findings(text)
    return jsonify({'started': started}), 202


@analysis_bp.route('/api/analyze/async', methods=['POST'])
@_api_login_required
@validate_origin
def analyze_async_start():
    """Start the analysis as a background job; return {job_id} immediately.
    Idempotent: an identical in-flight or just-finished request returns the same
    job rather than launching a duplicate."""
    _analysis_cleanup()
    data = request.get_json(silent=True) or {}
    uid = current_user.id
    idem = _analysis_idem_key(uid, data)

    # Idempotency — return an existing running / freshly-finished job for this key.
    with _ANALYSIS_LOCK:
        for jid, j in _ANALYSIS_JOBS.items():
            if j.get('user_id') == uid and j.get('idem') == idem:
                if j.get('status') == 'running':
                    return jsonify({'job_id': jid, 'status': 'running', 'async': True, 'idempotent': True})
                fin = j.get('finished', 0)
                if j.get('status') in ('complete', 'failed') and (time.time() - fin) < _ANALYSIS_DEDUP_WINDOW:
                    return jsonify({'job_id': jid, 'status': j['status'], 'async': True, 'idempotent': True})

    job_id = _an_uuid.uuid4().hex
    client_ip = request.remote_addr or '127.0.0.1'   # forward to the internal call so the
                                                      # rate limiter keys on the REAL user, not
                                                      # the shared internal test-client IP.
    with _ANALYSIS_LOCK:
        _ANALYSIS_JOBS[job_id] = {'status': 'running', 'started': time.time(),
                                  'idem': idem, 'user_id': uid,
                                  'stage': 'queued', 'message': 'Starting analysis...', 'pct': 3}
    app_obj = current_app._get_current_object()

    def _bg():
        started = time.time()
        try:
            with app_obj.app_context():
                client = app_obj.test_client()
                # Authenticate the internal request AS the user (Flask-Login reads
                # _user_id from the session) — no signed-cookie forwarding needed.
                with client.session_transaction() as sess:
                    sess['_user_id'] = str(uid)
                    sess['_fresh'] = True
                # No Origin header -> validate_origin allows it on a valid session.
                # environ_base forwards the real client IP so /api/analyze's rate
                # limiter (keyed on remote_addr) counts against the USER, not the
                # shared internal test-client IP — otherwise 20/hr becomes global.
                resp = client.post('/api/analyze', json=data,
                                   headers={'X-Requested-With': 'XMLHttpRequest',
                                            'X-OW-Analysis-Job': job_id},
                                   environ_base={'REMOTE_ADDR': client_ip})
                body = resp.get_json(silent=True)
                ok = resp.status_code == 200
                with _ANALYSIS_LOCK:
                    _ANALYSIS_JOBS[job_id] = {
                        'status': 'complete' if ok else 'failed',
                        'started': started, 'finished': time.time(),
                        'idem': idem, 'user_id': uid, 'status_code': resp.status_code,
                        'result': body if ok else None,
                        'error': None if ok else ((body or {}).get('error') if body
                                                   else (resp.get_data(as_text=True) or '')[:300]),
                    }
        except Exception as e:
            with _ANALYSIS_LOCK:
                _ANALYSIS_JOBS[job_id] = {'status': 'failed', 'started': started,
                                          'finished': time.time(), 'idem': idem,
                                          'user_id': uid, 'error': f'{type(e).__name__}: {e}'}

    _ANALYSIS_POOL.submit(_bg)
    return jsonify({'job_id': job_id, 'status': 'running', 'async': True})


@analysis_bp.route('/api/analyze/status/<job_id>', methods=['GET'])
@_api_login_required
def analyze_async_status(job_id):
    """Poll an analysis job. Returns {status: running|complete|failed, result?}."""
    with _ANALYSIS_LOCK:
        j = _ANALYSIS_JOBS.get(job_id)
    if not j:
        return jsonify({'status': 'unknown', 'error': 'job not found or expired'}), 404
    if j.get('user_id') != current_user.id:
        return jsonify({'error': 'forbidden'}), 403
    return jsonify(j)


@analysis_bp.route('/api/analyze', methods=['POST'])
@_api_login_required  # Use API-friendly decorator
@validate_origin  # SECURITY: CSRF protection
@_limiter.limit("20 per hour")  # SECURITY: Max 20 analyses per hour per user
def analyze_property():
    """Analyze a property (protected endpoint)"""
    
    # Track analysis start
    try:
        from funnel_tracker import track_from_request
        track_from_request('analysis_started', request, user_id=current_user.id)
    except Exception:
        pass
    
    logging.info(f"🎯 Analysis request from {current_user.email} (credits: {current_user.analysis_credits})")
    logging.info("")
    
    # Check credits (pay-per-use system) with FREE TIER bypass (v5.59.34)
    logging.info("🔍 CHECKING CREDITS...")
    logging.info(f"   Current credits: {current_user.analysis_credits}")
    
    # Determine if this is a free-tier user (never paid)
    # Uses global _get('DEVELOPER_EMAILS')
    dev_emails = _get('DEVELOPER_EMAILS')
    is_developer = current_user.email.lower() in dev_emails
    has_paid = bool(current_user.stripe_customer_id) or is_developer or (current_user.analysis_credits >= 100)
    is_free_tier_user = not has_paid
    
    if current_user.analysis_credits <= 0:
        if is_free_tier_user:
            # FREE TIER with no credits: Block — must purchase
            logging.warning(f"🚫 FREE TIER BLOCKED: {current_user.email} has 0 credits, never paid")
            return jsonify({
                'error': 'No analysis credits',
                'message': 'Your free analysis has been used. Purchase credits to analyze more properties.',
                'credits_remaining': 0,
                'upgrade_url': url_for('pricing')
            }), 403
        else:
            # PAID USER with no credits: Block and redirect to pricing
            logging.warning("❌ CREDIT CHECK FAILED - Paid user with no credits remaining")
            logging.warning(f"   User {current_user.email} has {current_user.analysis_credits} credits")
            return jsonify({
                'error': 'No analysis credits',
                'message': 'You have no analysis credits remaining. Please purchase more credits to continue.',
                'credits_remaining': 0,
                'upgrade_url': url_for('pricing')
            }), 403
    
    logging.info(f"✅ CREDIT CHECK PASSED - User has {current_user.analysis_credits} credits (free_tier={is_free_tier_user})")
    logging.info("")
    
    # 🛡️ LEGAL PROTECTION: Verify user has consented to analysis disclaimer
    # NOTE: Consent is now collected in Settings/Onboarding, not here
    has_consent = ConsentRecord.has_current_consent(
        user_id=current_user.id,
        consent_type='analysis_disclaimer',
        required_version=_get('ANALYSIS_DISCLAIMER_VERSION')
    )
    
    if not has_consent:
        logging.warning(f"⚖️ User {current_user.id} analyzing without explicit consent - will prompt in settings")
        # Don't block - user will be prompted to consent in settings
        # We record the analysis but flag that consent should be obtained
    else:
        logging.info(f"✅ User {current_user.id} has valid consent for analysis")
    
    try:
        # v5.88.32: initialize research_data at function entry to avoid
        # UnboundLocalError on the cache-hit code path. Python sees
        # research_data assigned at lines 502 and 1420 and treats it as
        # function-local. If the cache HIT branch is taken (line 477),
        # neither assignment runs before line 1347 reads research_data,
        # raising "cannot access local variable 'research_data'".
        # Symptom: production users hitting cached analyses got 500 errors;
        # all 5 cassette replay tests failed identically because the
        # cassettes use deterministic inputs that always hit the cache
        # after the first run.
        research_data = None
        _fast_market_data = None
        _reasoning_tds_field_state = None  # Phase 1d: TDS field state for reasoning
        _reasoning_inspection_readings = None  # Phase 3: inspection findings (the moat)
        _reasoning_disclosure_readings = None  # disclosure findings (format-general, any state)

        data = request.get_json(silent=True) or {}
        _stage_job = request.headers.get('X-OW-Analysis-Job') or ''
        _stage_uid = current_user.id

        def _stage(stage, message, pct):
            _report_stage(_stage_job, _stage_uid, stage, message, pct)

        _stage('start', 'Starting analysis...', 5)

        # Log incoming analysis request
        logging.info(f"📊 Analysis request - Address: {data.get('property_address', 'N/A')[:50]}")
        
        # NEW: Check if job_id provided (async upload)
        job_id = data.get('job_id')
        if job_id:
            logging.info(f"📋 Analyze called with job_id: {job_id}")
        
        # Extract data - accept both text and PDF formats
        property_address = data.get('property_address', '')
        
        # Robust price handling - accept both string and number
        raw_price = data.get('property_price', 0)
        try:
            if raw_price:
                property_price = int(float(raw_price))  # Handle both string "925000" and number 925000
                if property_price <= 0 or property_price > 100000000:
                    logging.warning(f"Invalid property price: {property_price}")
                    return jsonify({'error': 'Property price must be between $1 and $100M'}), 400
                logging.info(f"Property price parsed: ${property_price:,}")
            else:
                property_price = 0
                logging.warning("No property price provided")
                return jsonify({'error': 'Property price is required. Please provide a valid asking price.'}), 400
        except (ValueError, TypeError) as e:
            logging.error(f"Price parsing error: {e}, raw_price={raw_price}")
            return jsonify({'error': 'Invalid property price format'}), 400
        
        # Accept text format (from upload endpoint)
        seller_disclosure_text = (data.get('seller_disclosure_text', '') or '').replace('\x00', '')
        inspection_report_text = (data.get('inspection_report_text', '') or '').replace('\x00', '')
        
        # NEW: If job_id provided, get text from completed job
        if job_id and (not seller_disclosure_text or not inspection_report_text):
            job = _get('job_manager').get_job(job_id)
            
            if not job:
                return jsonify({'error': 'Job not found', 'message': 'Upload job has expired or does not exist'}), 404
            
            # SECURITY: Verify job ownership
            if job.user_id != current_user.id:
                logging.warning(f"🚫 User {current_user.id} tried to analyze job {job_id} owned by {job.user_id}")
                return jsonify({'error': 'Unauthorized'}), 403
            
            # Check job status
            if job.status == 'failed':
                return jsonify({
                    'error': 'Document processing failed',
                    'message': job.error or 'Failed to process uploaded document'
                }), 400
            
            if job.status in ['queued', 'processing']:
                # Job still processing - return special status
                return jsonify({
                    'error': 'Document still processing',
                    'message': f'Please wait... {job.message}',
                    'status': job.status,
                    'progress': job.progress,
                    'total': job.total,
                    'job_id': job_id,
                    'retry_after': 2  # Seconds to wait before retrying
                }), 202  # 202 Accepted (processing)
            
            if job.status == 'complete' and job.result:
                # Use text from completed job
                document_text = job.result.get('text', '')
                # Phase 1b/1d: carry TDS field state if the worker extracted it.
                if job.result.get('tds_field_state') and not _reasoning_tds_field_state:
                    _reasoning_tds_field_state = job.result.get('tds_field_state')
                if job.result.get('inspection_readings') and not _reasoning_inspection_readings:
                    _reasoning_inspection_readings = job.result.get('inspection_readings')
                if job.result.get('disclosure_readings') and not _reasoning_disclosure_readings:
                    _reasoning_disclosure_readings = job.result.get('disclosure_readings')
                
                # Determine which document type this is based on request
                doc_type = data.get('document_type', 'inspection')  # Default to inspection
                
                if doc_type == 'disclosure':
                    seller_disclosure_text = document_text
                    logging.info(f"✅ Using disclosure text from job {job_id} ({len(document_text)} chars)")
                else:
                    inspection_report_text = document_text
                    logging.info(f"✅ Using inspection text from job {job_id} ({len(document_text)} chars)")
            else:
                return jsonify({
                    'error': 'Job incomplete',
                    'message': 'Document processing has not completed successfully'
                }), 400
        
        # Also accept PDF format (legacy)
        disclosure_pdf = data.get('disclosure_pdf', '')
        inspection_pdf = data.get('inspection_pdf', '')
        
        buyer_profile_data = data.get('buyer_profile', {})
        
        # If PDFs provided, extract text (with vision fallback for scanned/DocuSign PDFs)
        from pdf_handler import is_meaningful_extraction, extract_text_via_vision
        
        if disclosure_pdf and not seller_disclosure_text:
            if ',' in disclosure_pdf:
                disclosure_pdf = disclosure_pdf.split(',')[1]
            pdf_bytes = base64.b64decode(disclosure_pdf)
            
            # For seller disclosures: ALWAYS use vision extraction
            # Reason: TDS forms have handwritten answers, checked boxes, and annotations
            # that are the MOST IMPORTANT content. Text extractors get printed form labels
            # but miss handwritten entries. Vision reads the actual page images.
            logging.info("📄 Disclosure PDF: Using vision extraction for handwriting accuracy")
            vision_result = extract_text_via_vision(disclosure_pdf, document_type='seller_disclosure')
            if vision_result and vision_result.get('text'):
                seller_disclosure_text = vision_result['text']
                logging.info(f"✅ Vision extraction for disclosure: {len(seller_disclosure_text)} chars")
            else:
                # Fallback to text extraction if vision fails
                logging.warning("⚠️ Vision extraction failed for disclosure, falling back to text extraction")
                result = _get('pdf_handler').extract_text_from_bytes(pdf_bytes)
                seller_disclosure_text = result.get('text', '') if isinstance(result, dict) else result
        
        if inspection_pdf and not inspection_report_text:
            if ',' in inspection_pdf:
                inspection_pdf = inspection_pdf.split(',')[1]
            pdf_bytes = base64.b64decode(inspection_pdf)
            
            # For inspection reports: try text extraction first (usually typed/digital)
            # Fall back to vision if quality is poor
            result = _get('pdf_handler').extract_text_from_bytes(pdf_bytes)
            inspection_report_text = result.get('text', '') if isinstance(result, dict) else result
            
            # Quality check - fall back to vision if extraction is garbage
            is_good, reason = is_meaningful_extraction(inspection_report_text, result.get('page_count', 1) if isinstance(result, dict) else 1)
            if not is_good:
                logging.warning(f"Inspection text extraction poor ({reason}), trying vision fallback")
                vision_result = extract_text_via_vision(inspection_pdf, document_type='inspection_report')
                if vision_result and vision_result.get('text'):
                    inspection_report_text = vision_result['text']
                    logging.info(f"Vision fallback succeeded for inspection: {len(inspection_report_text)} chars")
        
        # Documents are optional — analysis depth scales with what is provided.
        # State 1: address only            → market + environmental + permit analysis
        # State 2: address + disclosure     → adds Transparency Report + inspector checklist
        # State 3: address + inspection     → repair costs + risk + offer strategy (NO transparency/disclosure-gap; nothing to cross-reference)
        # State 4: address + both documents → full offer strategy (existing behaviour)
        has_disclosure = bool(seller_disclosure_text and seller_disclosure_text.strip())
        has_inspection = bool(inspection_report_text and inspection_report_text.strip())
        analysis_depth = (
            'full' if (has_disclosure and has_inspection)
            else 'disclosure_only' if has_disclosure
            else 'inspection_only' if has_inspection
            else 'address_only'
        )
        logging.info(f"📊 Analysis depth: {analysis_depth} (disclosure={has_disclosure}, inspection={has_inspection})")

        # Create property record
        property = Property(
            user_id=current_user.id,
            address=property_address,
            price=property_price or buyer_profile_data.get('max_budget'),
            status='pending'
        )
        db.session.add(property)
        db.session.flush()  # Get property ID
        
        # ═══════════════════════════════════════════════════════════════
        # PRIVACY-FIRST ARCHITECTURE:
        # PDFs are parsed client-side in user's browser
        # Only extracted text is sent to server (NOT the PDF files!)
        # We NEVER save document files to disk
        # ═══════════════════════════════════════════════════════════════
        
        logging.info("🔒 PRIVACY MODE: Text received from client-side parsing")
        logging.info(f"📄 Disclosure text: {len(seller_disclosure_text)} characters")
        logging.info(f"📄 Inspection text: {len(inspection_report_text)} characters")
        logging.info("✅ NO FILES SAVED - True privacy architecture!")
        
        # Create document records for metadata only
        # NOTE: file_path is required by DB but file doesn't exist - using placeholder
        disclosure_doc = Document(
            property_id=property.id,
            document_type='seller_disclosure',
            filename='parsed_in_browser.txt',
            file_path='CLIENT_SIDE_PARSED',  # Placeholder - file was parsed in browser, never uploaded
            file_size_bytes=len(seller_disclosure_text.encode('utf-8'))
            # NO extracted_text - not stored in DB for privacy!
        )
        db.session.add(disclosure_doc)
        
        inspection_doc = Document(
            property_id=property.id,
            document_type='inspection_report',
            filename='parsed_in_browser.txt',
            file_path='CLIENT_SIDE_PARSED',  # Placeholder - file was parsed in browser, never uploaded
            file_size_bytes=len(inspection_report_text.encode('utf-8'))
            # NO extracted_text - not stored in DB for privacy!
        )
        db.session.add(inspection_doc)
        
        # Run analysis
        buyer_profile = BuyerProfile(
            max_budget=buyer_profile_data.get('max_budget', 0),
            repair_tolerance=buyer_profile_data.get('repair_tolerance', 'moderate'),
            ownership_duration=buyer_profile_data.get('ownership_duration', '3-7'),
            biggest_regret=buyer_profile_data.get('biggest_regret', ''),
            replaceability=buyer_profile_data.get('replaceability', 'somewhat_unique'),
            deal_breakers=buyer_profile_data.get('deal_breakers', [])
        )
        
        # CRITICAL: Initialize caching and confidence systems
        cache = AnalysisCache()
        confidence_scorer = ConfidenceScorer()
        
        # Generate cache key
        buyer_profile_dict = {
            'max_budget': buyer_profile_data.get('max_budget', 0),
            'repair_tolerance': buyer_profile_data.get('repair_tolerance', 'moderate'),
            'ownership_duration': buyer_profile_data.get('ownership_duration', '3-7'),
            'biggest_regret': buyer_profile_data.get('biggest_regret', ''),
            'replaceability': buyer_profile_data.get('replaceability', 'somewhat_unique'),
            'deal_breakers': buyer_profile_data.get('deal_breakers', [])
        }
        
        cache_key = cache.generate_cache_key(
            inspection_text=inspection_report_text,
            disclosure_text=seller_disclosure_text,
            asking_price=property_price or buyer_profile_data.get('max_budget', 0),
            buyer_profile=buyer_profile_dict
        )
        
        # Try to get cached result
        cached_result = cache.get(cache_key)
        
        if cached_result:
            # Cache hit - instant response
            logging.info(f"✅ Cache HIT - returning cached analysis for {property_address}")
            result_dict = cached_result
            
            # CRITICAL: Validate cached result has property_price (Bug #27 - old cache entries)
            if 'property_price' not in result_dict or result_dict.get('property_price', 0) == 0:
                logging.warning("⚠️ Cached result missing property_price - invalidating cache entry")
                # Invalidate this cache entry and re-run analysis
                cached_result = None
                result_dict = None
            else:
                logging.info(f"✅ Cached result validated with property_price: ${result_dict['property_price']:,}")
        
        if not cached_result:
            # Cache miss OR invalid cache - run full analysis
            logging.info(f"🔄 Cache MISS or invalid - running full analysis for {property_address}")
            
            # Determine price for analysis
            price_to_use = property_price or buyer_profile_data.get('max_budget', 0)
            logging.info(f"💰 Analysis price: ${price_to_use:,}")
            
            # 🤖 MARKET DATA: Fetch RentCast synchronously first (2-3s), then run full research in parallel
            # This guarantees AVM + comps are always available for the offer strategy
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
            research_data = None
            # === MARKET DATA DEBUG ===
            rentcast_key = os.environ.get('RENTCAST_API_KEY', '')
            logging.warning(f"[MARKET] 🔑 RENTCAST_API_KEY: {'SET (' + str(len(rentcast_key)) + ' chars)' if rentcast_key else 'NOT SET'}")
            logging.warning(f"[MARKET] 📍 Address length: {len(property_address)}")

            # ── FAST MARKET FETCH: RentCast only, synchronous, ~2s ──────────────
            _fast_market_data = None
            if property_address and len(property_address) >= 15 and rentcast_key:
                try:
                    import requests as _rreq
                    _zip = None
                    import re as _re2
                    from address_utils import extract_zip as _xz
                    _zip = _xz(property_address) or None   # v5.89.339: last token, never the house number
                    
                    # AVM and market-stats are INDEPENDENT RentCast calls (market
                    # only needs the zip, not the AVM result). Fetch them
                    # concurrently instead of AVM-then-market — saves up to the
                    # market call's ~6s off this fast-path. (v5.89.261)
                    # v5.89.356: through the shared cache + monthly budget. The
                    # research agent asks for the same two answers seconds later
                    # and now gets them from the cache instead of RentCast.
                    from rentcast_cache import rentcast_get as _rc_get

                    def _get_avm():
                        return _rc_get('avm/value',
                                       params={'address': property_address, 'compCount': 10, 'maxRadius': 5, 'daysOld': 180},
                                       timeout=8, api_key=rentcast_key)

                    def _get_market():
                        if not _zip:
                            return None
                        return _rc_get('markets', params={'zipCode': _zip, 'historyRange': 1},
                                       timeout=6, api_key=rentcast_key)

                    with ThreadPoolExecutor(max_workers=2) as _rc_ex:
                        _avm_fut = _rc_ex.submit(_get_avm)
                        _ms_fut = _rc_ex.submit(_get_market)
                        _avm_resp = _avm_fut.result()
                        try:
                            _ms_resp = _ms_fut.result()
                        except Exception as _mse0:
                            logging.warning(f"[MARKET] MarketStats fast fetch failed: {_mse0}")
                            _ms_resp = None
                    logging.warning(f"[MARKET] ⚡ Fast RentCast AVM: HTTP {_avm_resp.status_code}")
                    if _avm_resp.status_code == 200:
                        _avm = _avm_resp.json()
                        _comps_raw = _avm.get('comparables', []) or []
                        _comps = []
                        for _comp in _comps_raw:
                            _cprice = int(_comp.get('price', 0) or 0)
                            if _cprice <= 0: continue
                            _csq = int(_comp.get('squareFootage', 0) or 0)
                            _comps.append({
                                # v5.89.311: address/year/sold_date added. The fast path
                                # kept only numbers, so "here are the 10 comps we used"
                                # had nothing to identify them by — a customer asked for
                                # exactly this report. Mirrors the richer shape already
                                # captured in property_research_agent.py.
                                'address': _comp.get('formattedAddress', _comp.get('addressLine1', '')) or '',
                                'price': _cprice,
                                'sqft': _csq,
                                'price_per_sqft': round(_cprice/_csq, 2) if _csq > 0 else 0,
                                'bedrooms': int(_comp.get('bedrooms', 0) or 0),
                                'bathrooms': float(_comp.get('bathrooms', 0) or 0),
                                'year_built': int(_comp.get('yearBuilt', 0) or 0),
                                'days_on_market': int(_comp.get('daysOnMarket', 0) or 0),
                                'status': _comp.get('status', '') or '',
                                'sold_date': _comp.get('removedDate', '') or '',
                                'distance_miles': round(float(_comp.get('distance', 0) or 0), 2),
                            })

                        _ms_data = {}
                        if _zip and _ms_resp is not None and _ms_resp.status_code == 200:
                            try:
                                _ms_json = _ms_resp.json()
                                _sale = _ms_json.get('saleData', _ms_json)
                                _ms_data = {
                                    'zip_code': _zip,
                                    'average_days_on_market': int(_sale.get('averageDaysOnMarket', 0) or 0),
                                    'median_days_on_market': int(_sale.get('medianDaysOnMarket', 0) or 0),
                                    'total_listings': int(_sale.get('totalListings', 0) or 0),
                                    'new_listings': int(_sale.get('newListings', 0) or 0),
                                    'median_price_per_sqft': float(_sale.get('medianPricePerSquareFoot', 0) or 0),
                                    'average_sale_price': int(_sale.get('averagePrice', 0) or 0),
                                }
                                logging.warning(f"[MARKET] ⚡ Fast MarketStats: DOM={_ms_data.get('average_days_on_market')} listings={_ms_data.get('total_listings')}")
                            except Exception as _mse:
                                logging.warning(f"[MARKET] MarketStats parse failed: {_mse}")
                        
                        _fast_market_data = {
                            'tool_results': [
                                {'tool_name': 'rentcast', 'status': 'success', 'data': {
                                    'found': True,
                                    'avm_price': int(_avm.get('price', 0) or 0),
                                    'avm_price_low': int(_avm.get('priceRangeLow', 0) or 0),
                                    'avm_price_high': int(_avm.get('priceRangeHigh', 0) or 0),
                                    'comparables': _comps,
                                }},
                                {'tool_name': 'market_stats', 'status': 'success' if _ms_data else 'skipped', 'data': _ms_data},
                            ],
                            'tools_succeeded': 1 + (1 if _ms_data else 0),
                        }
                        logging.warning(f"[MARKET] ⚡ Fast market fetch: AVM=${_avm.get('price',0):,} comps={len(_comps)}")
                except Exception as _fme:
                    logging.warning(f"[MARKET] Fast market fetch failed: {_fme}")
            research_future = None
            _research_executor = None
            _research_deadline = 0.0
            if property_address and len(property_address) >= 15:
                def _run_research(addr):
                    try:
                        _ai_client = None
                        try:
                            import anthropic as _anthropic
                            _api_key = os.environ.get('ANTHROPIC_API_KEY')
                            if _api_key:
                                _ai_client = _anthropic.Anthropic(api_key=_api_key)
                        except Exception:
                            pass
                        logging.warning(f"[MARKET] 🤖 Research thread starting: {addr[:50]}")
                        _rc_key = os.environ.get('RENTCAST_API_KEY', '')
                        logging.warning(f"[MARKET] 🔑 Thread RENTCAST: {'SET' if _rc_key else 'MISSING'}")
                        agent = PropertyResearchAgent(ai_client=_ai_client)
                        result = agent.research(addr)
                        logging.warning(f"[MARKET] 🤖 Research done: {result.get('tools_succeeded',0)} ok, {result.get('tools_failed',0)} fail")
                        for tr in (result.get('tool_results') or []):
                            # v5.88.23: (tr.get('error') or '')[:60] handles the case
                            # where the tool result has 'error': None explicitly.
                            # The previous tr.get('error', '')[:60] crashed because
                            # dict.get returns None (not the default '') when the
                            # key exists with value None. This crash was masking
                            # research results across all analyses since v5.59.x.
                            _err = (tr.get('error') or '')
                            logging.warning(f"[MARKET]   tool={tr.get('tool_name')} status={tr.get('status')} ms={tr.get('duration_ms',0)} err={_err[:60]}")
                        return result
                    except Exception as e:
                        logging.warning(f"🤖 Background research failed: {e}", exc_info=True)
                        return None
                
                _research_executor = ThreadPoolExecutor(max_workers=1)
                research_future = _research_executor.submit(_run_research, property_address)
                import time as _time_rs
                _research_deadline = _time_rs.time() + 25
                logging.info(f"🤖 Research agent started for: {property_address[:50]}")

            # v5.89.369: do NOT block here. The research agent (public records,
            # market data, Sonnet synthesis) used to be awaited for up to 25s
            # before any document work began, although nothing before the
            # cross-reference step uses it. The engine now resolves it right
            # where it is first needed (research_resolver), so it runs in
            # parallel with document parsing. Same 25s budget, counted from when
            # research STARTED, so after a long parse there is usually no wait.
            _rs = {'done': False, 'raw': None, 'eff': None}

            def _resolve_research():
                if _rs['done']:
                    return _rs['eff']
                _rs['done'] = True
                raw = None
                if research_future is not None:
                    import time as _time_rw
                    _rw_t0 = _time_rw.time()
                    try:
                        raw = research_future.result(timeout=max(0.0, _research_deadline - _rw_t0))
                        if raw:
                            logging.warning(f"[MARKET] 🤖 Research complete: {raw.get('tools_succeeded', 0)} tools in {raw.get('research_time_ms', 0)}ms")
                            tool_results = raw.get('tool_results', [])
                            rc = next((t for t in tool_results if t.get('tool_name') == 'rentcast'), None)
                            ms = next((t for t in tool_results if t.get('tool_name') == 'market_stats'), None)
                            logging.warning(f"[MARKET] 🏠 RentCast: {rc.get('status') if rc else 'not run'} AVM={rc.get('data', {}).get('avm_price', 0) if rc and rc.get('data') else 0}")
                            logging.warning(f"[MARKET] 📊 MarketStats: {ms.get('status') if ms else 'not run'}")
                    except FuturesTimeoutError:
                        logging.warning("🤖 Research timed out (25s budget) — proceeding without")
                    except Exception as e:
                        logging.warning(f"🤖 Research failed: {e}")
                    finally:
                        if _research_executor is not None:
                            _research_executor.shutdown(wait=False)
                    try:
                        from ai_json import record_stage_timing
                        record_stage_timing('research_wait', (_time_rw.time() - _rw_t0) * 1000.0)
                    except Exception:
                        pass
                # Use fast market data if full research timed out or failed
                eff = raw or _fast_market_data
                if _fast_market_data and raw:
                    _full_tools = {t.get('tool_name') for t in (raw.get('tool_results') or [])}
                    for _ft in (_fast_market_data.get('tool_results') or []):
                        if _ft.get('tool_name') not in _full_tools:
                            raw['tool_results'].append(_ft)
                    eff = raw
                _rs['raw'], _rs['eff'] = raw, eff
                return eff

            # ── FEATURE 6: SSE progress — emit real phase updates ──
            import uuid as _uuid
            sse_job_id = _uuid.uuid4().hex
            try:
                from app import set_analysis_progress
                _sp = set_analysis_progress
            except Exception:
                _sp = lambda jid, phase, msg, pct: None

            # ── BRANCH ON ANALYSIS DEPTH ──────────────────────────────────────
            # address_only:     skip intelligence engine entirely — return research data only
            # disclosure_only:  run intelligence with empty inspection string (disclosure analysis)
            # full:             existing behaviour — both documents through full pipeline
            # -----------------------------------------------------------------

            if analysis_depth == 'address_only':
                # No documents — build result dict from research data only.
                # No Anthropic API calls, no document parsing, no offer strategy.
                logging.info("📍 Address-only analysis — skipping intelligence engine")
                _stage('research', 'Checking public records and market data...', 40)
                _effective_research = _resolve_research()
                research_data = _rs['raw']
                _sp(sse_job_id, 'research', 'Querying public records...', 40)
                _sp(sse_job_id, 'complete', 'Analysis complete!', 100)

                # Extract market data from research results
                _rc = None
                _ms = None
                _flood = None
                _env = None
                _schools = None
                _permits = None
                _eq = None
                _air = None
                if _effective_research:
                    for _t in (_effective_research.get('tool_results') or []):
                        _tn = _t.get('tool_name', '')
                        _td = _t.get('data') or {}
                        if _tn == 'rentcast': _rc = _td
                        elif _tn == 'market_stats': _ms = _td
                        elif _tn == 'flood_zone': _flood = _td
                        elif _tn in ('california_hazards', 'environmental'): _env = _td
                        elif _tn == 'school_ratings': _schools = _td
                        elif _tn == 'permit_history': _permits = _td
                        elif _tn == 'earthquake_history': _eq = _td
                        elif _tn == 'air_quality': _air = _td

                _avm = int((_rc or {}).get('avm_price', 0))
                _avm_low = int((_rc or {}).get('avm_price_low', 0))
                _avm_high = int((_rc or {}).get('avm_price_high', 0))
                _price_gap_pct = round(((price_to_use - _avm) / _avm * 100), 1) if _avm else 0
                _comps = (_rc or {}).get('comparables', []) or []
                _dom = int((_ms or {}).get('average_days_on_market', 0))
                _listings = int((_ms or {}).get('total_listings', 0))

                result_dict = {
                    'analysis_depth': 'address_only',
                    'property_address': property_address,
                    'property_price': price_to_use,
                    'offer_score': None,
                    'risk_level': None,
                    'risk_score': None,
                    'repair_costs': None,
                    'offer_strategy': None,
                    'negotiation_strategy': None,
                    'deal_breakers': [],
                    'transparency_score': None,
                    'seller_grade': None,
                    'cross_reference': None,
                    'strategic_options': [],
                    'inspection_priorities': [],
                    'market_context': {
                        'avm_price': _avm,
                        'avm_price_low': _avm_low,
                        'avm_price_high': _avm_high,
                        'price_vs_avm_pct': _price_gap_pct,
                        'comparables_count': len(_comps),
                        # v5.89.311: send the ACTUAL comp rows, not just the count. The
                        # address-only path computed the full list and then discarded it,
                        # so the UI could say "10 comparables" but had nothing to show
                        # when a customer asked which 10 were used.
                        'comparables': _comps,
                        'average_days_on_market': _dom,
                        'total_listings': _listings,
                        'median_price_per_sqft': float((_ms or {}).get('median_price_per_sqft', 0)),
                    },
                    'environmental': {
                        'flood_zone': (_flood or {}).get('flood_zone', 'Unknown'),
                        'flood_risk': (_flood or {}).get('flood_risk', 'Unknown'),
                        'wildfire_risk': (_env or {}).get('wildfire_risk', 'Unknown'),
                        'seismic_zone': (_env or {}).get('seismic_zone', 'Unknown'),
                        'air_quality_index': int((_air or {}).get('aqi', 0)),
                    },
                    'neighborhood': {
                        'school_rating': float((_schools or {}).get('average_rating', 0)),
                        'school_name': (_schools or {}).get('elementary_school', ''),
                    },
                    'permit_flags': (_permits or {}).get('flags', []),
                    'permit_count': int((_permits or {}).get('permit_count', 0)),
                    'recent_earthquakes': (_eq or {}).get('recent_earthquakes', [])[:3],
                    'research_data': _effective_research,
                }

            else:
                # disclosure_only, inspection_only, or full — run intelligence engine
                if analysis_depth == 'disclosure_only':
                    _sp(sse_job_id, 'parsing',     'Parsing disclosure...', 15)
                    _sp(sse_job_id, 'research',    'Querying public records...', 30)
                    _sp(sse_job_id, 'crossref',    'Analysing seller disclosure...', 55)
                    _sp(sse_job_id, 'offer_strat', 'Building inspector checklist...', 80)
                elif analysis_depth == 'inspection_only':
                    _sp(sse_job_id, 'parsing',      'Parsing inspection report...', 15)
                    _sp(sse_job_id, 'research',     'Querying public records...', 30)
                    _sp(sse_job_id, 'repair_costs', 'Calculating repair costs...', 55)
                    _sp(sse_job_id, 'risk_dna',     'Building Property Risk DNA™...', 75)
                    _sp(sse_job_id, 'offer_strat',  'Generating offer strategy...', 88)
                else:
                    _sp(sse_job_id, 'parsing',     'Parsing documents...', 15)
                    _sp(sse_job_id, 'research',    'Querying public records...', 30)
                    _sp(sse_job_id, 'crossref',    'Cross-referencing disclosure vs inspection...', 50)
                    _sp(sse_job_id, 'repair_costs','Calculating repair costs...', 65)
                    _sp(sse_job_id, 'risk_dna',    'Building Property Risk DNA™...', 78)
                    _sp(sse_job_id, 'offer_strat', 'Generating offer strategy...', 88)

                result = _get('intelligence').analyze_property(
                    seller_disclosure_text=seller_disclosure_text,
                    inspection_report_text=inspection_report_text,
                    property_price=price_to_use,
                    buyer_profile=buyer_profile,
                    property_address=property_address,
                    research_resolver=_resolve_research,
                    progress_callback=_stage,
                )
                _stage('finishing', 'Estimating repairs and permits, finishing your report...', 92)
                _resolve_research()          # no-op unless the engine never needed it
                research_data = _rs['raw']

                _sp(sse_job_id, 'complete', 'Analysis complete!', 100)
                logging.info("✅ Intelligence analysis complete")
            
            # Convert PropertyAnalysis to JSON-serializable dict
            # Only needed when intelligence engine ran (disclosure_only or full)
            if analysis_depth != 'address_only':
                from dataclasses import asdict
                import datetime as dt
                from enum import Enum
                import numpy as np
                
                def convert_value(obj):
                    """Convert a single value to JSON-serializable format"""
                    if isinstance(obj, (dt.datetime, dt.date)):
                        return obj.isoformat()
                    elif isinstance(obj, Enum):
                        return obj.value
                    elif isinstance(obj, np.ndarray):
                        return obj.tolist()
                    elif hasattr(obj, 'to_dict') and callable(obj.to_dict):
                        return obj.to_dict()
                    elif hasattr(obj, '__dataclass_fields__'):
                        return asdict(obj, dict_factory=dict_factory)
                    else:
                        return obj
                
                def dict_factory(fields):
                    return {k: convert_value(v) for k, v in fields}
                
                result_dict = asdict(result, dict_factory=dict_factory)
                
                def clean_dict(obj):
                    import numpy as np
                    if isinstance(obj, np.ndarray):
                        return obj.tolist()
                    elif isinstance(obj, dict):
                        return {k: clean_dict(v) for k, v in obj.items()}
                    elif isinstance(obj, list):
                        return [clean_dict(item) for item in obj]
                    elif isinstance(obj, Enum):
                        return obj.value
                    elif isinstance(obj, (dt.datetime, dt.date)):
                        return obj.isoformat()
                    else:
                        return obj
                
                result_dict = clean_dict(result_dict)
                result_dict['analysis_depth'] = analysis_depth
        
        # ── State Disclosure Intelligence (v5.62.85) ────────────────────
        # Detect state from property address or document text, inject
        # state-specific disclosure context into the result.
        try:
            from state_disclosures import detect_state_from_zip, detect_state_from_text, get_state_context
            _state = None
            # Try ZIP first
            _addr = result_dict.get('property_address', '') or ''
            import re as _re
            from address_utils import extract_zip as _xz_state
            _zip_for_state = _xz_state(_addr)
            if _zip_for_state:
                _state = detect_state_from_zip(_zip_for_state)
            # Fallback to text detection
            if not _state:
                _text = seller_disclosure_text[:5000] if 'seller_disclosure_text' in dir() else ''
                if _text:
                    _state = detect_state_from_text(_text)
            # Build context
            if _state:
                _ctx = get_state_context(_state)
                result_dict['state_context'] = {
                    'state_code': _ctx.state_code,
                    'state_name': _ctx.state_name,
                    'disclosure_level': _ctx.disclosure_level,
                    'primary_form': _ctx.primary_form,
                    'disclosure_notes': _ctx.disclosure_notes,
                    'buyer_protections': _ctx.buyer_protections,
                    'common_hazards': _ctx.common_hazards,
                    'legal_disclaimer': _ctx.legal_disclaimer,
                }
        except Exception as _e:
            logging.warning(f"State context detection failed: {_e}")
        # ── End State Disclosure Intelligence ────────────────────────────
        
        # Clean up category names (remove underscores, title case)
        _rs = result_dict.get('risk_score') or {}
        if _rs and 'category_scores' in _rs:
            for cat in _rs['category_scores']:
                if 'category' in cat and isinstance(cat['category'], str):
                    # Replace underscores with spaces and title case
                    cat['category'] = cat['category'].replace('_', ' & ').title()
        
        # Professional cleanup for detailed expert output
        import re
        _rs_db = result_dict.get('risk_score') or {}
        if _rs_db and 'deal_breakers' in _rs_db:
            cleaned_breakers = []
            seen_issues = set()
            
            for breaker in _rs_db['deal_breakers']:
                clean_text = breaker
                
                # STEP 1: Remove programmer/system artifacts
                
                # Remove severity prefixes at start
                clean_text = re.sub(r'^(CRITICAL|MAJOR|MODERATE|MINOR)\s*[:\-]?\s*', '', clean_text, flags=re.IGNORECASE)
                
                # Remove programmer variable names (words with underscores)
                clean_text = re.sub(r'\b[a-z]+_[a-z_]+\b', '', clean_text, flags=re.IGNORECASE)
                
                # Remove internal system data references
                clean_text = re.sub(r'(?:with\s+)?(?:risk\s+)?score\s+\d+/\d+', '', clean_text, flags=re.IGNORECASE)
                clean_text = re.sub(r'severity\s*:\s*\d+', '', clean_text, flags=re.IGNORECASE)
                
                # Remove ALL CAPS segments (even in middle of sentence)
                clean_text = re.sub(r'\b[A-Z][A-Z\s\-]{2,}[A-Z]\b\s*[\-:]?\s*', '', clean_text)
                
                # Remove separator artifacts
                clean_text = re.sub(r'[=\-]{3,}', '', clean_text)
                clean_text = re.sub(r'^[-•*]\s*', '', clean_text, flags=re.MULTILINE)
                
                # CRITICAL: Remove leading colons (often left after prefix removal)
                clean_text = re.sub(r'^\s*:\s*', '', clean_text)
                
                # STEP 2: Fix grammar issues
                
                # Fix common grammar errors
                clean_text = re.sub(r'\bdisclose\b(?!\w)', 'disclosed', clean_text, flags=re.IGNORECASE)
                clean_text = re.sub(r'\bobserve\b(?!\w)', 'observed', clean_text, flags=re.IGNORECASE)
                
                # NOTE: DO NOT add periods between lowercase and uppercase automatically
                # This breaks proper nouns like "Federal Pacific", "Foundation Structure", etc.
                
                # STEP 3: Clean up formatting (keep detailed content)
                clean_text = re.sub(r'\s+', ' ', clean_text).strip()
                clean_text = re.sub(r'\s+([.,;:!?])', r'\1', clean_text)
                
                # Remove trailing incomplete fragments
                clean_text = re.sub(r',?\s+OR[.,]?\s*$', '', clean_text, flags=re.IGNORECASE)
                
                # Fix incomplete last words (but keep detailed explanations)
                words = clean_text.split()
                if words and len(words[-1].rstrip('.,;:!?')) <= 2:
                    last_word = words[-1].rstrip('.,;:!?').lower()
                    if last_word in ['ye', 't', 'or', 'in', 'on', 'at', 'to']:
                        words = words[:-1]
                        clean_text = ' '.join(words)
                
                # STEP 4: Quality filters (but keep detailed content)
                
                # Must be at least 50 characters (detailed enough)
                if len(clean_text) < 50:
                    continue
                
                # Must not be all caps
                if clean_text.isupper():
                    continue
                
                # Must not end with colon
                if clean_text.endswith(':'):
                    continue
                
                # Filter recommendations/advice (not actual issues)
                advice_patterns = [
                    r'^consider\s+',
                    r'^completion\s+',
                    r'^recommend',
                    r'^suggest',
                    r'^should\s+consider',
                    r'^advise',
                    r'^buyer\s+should'
                ]
                if any(re.search(pattern, clean_text, re.IGNORECASE) for pattern in advice_patterns):
                    continue
                
                # Filter vague/generic statements (but keep detailed ones)
                if len(clean_text) < 100:  # Only check if relatively short
                    vague_patterns = [
                        r'^issues?\s+(?:with|in|noted)',
                        r'^concerns?\s+(?:with|in|about)',
                        r'^problems?\s+(?:with|in|found)',
                        r'^defects?\s+(?:were|noted)',
                        r'the following',
                        r'items? (?:were )?found',
                        r'repairs? (?:are )?needed'
                    ]
                    if any(re.search(pattern, clean_text, re.IGNORECASE) for pattern in vague_patterns):
                        continue
                
                # Must mention specific components (not just meta-commentary)
                specific_components = [
                    'panel', 'breaker', 'wiring', 'electrical', 'circuit',
                    'roof', 'shingle', 'flashing', 'gutter', 'soffit',
                    'foundation', 'basement', 'crawl', 'slab', 'footing',
                    'plumbing', 'pipe', 'drain', 'sewer', 'water', 'leak',
                    'hvac', 'furnace', 'ac', 'heating', 'cooling', 'duct',
                    'window', 'door', 'wall', 'floor', 'ceiling',
                    'insulation', 'vapor', 'ventilation',
                    'structural', 'beam', 'joist', 'framing',
                    'crack', 'damage', 'corrosion', 'rust', 'mold', 'rot'
                ]
                has_component = any(comp in clean_text.lower() for comp in specific_components)
                if not has_component:
                    continue
                
                # STEP 4: Deduplicate
                # Extract key terms for comparison
                key_terms = re.sub(r'[^a-z0-9\s]', '', clean_text.lower())
                key_terms = ' '.join(sorted(set(key_terms.split())))[:80]
                
                # Check if similar to existing items
                is_duplicate = False
                for existing in seen_issues:
                    # Count common words
                    existing_words = set(existing.split())
                    new_words = set(key_terms.split())
                    common = existing_words & new_words
                    # If more than 60% overlap, it's a duplicate
                    if len(common) > 0.6 * min(len(existing_words), len(new_words)):
                        is_duplicate = True
                        break
                
                if is_duplicate:
                    continue
                
                seen_issues.add(key_terms)
                
                # STEP 5: Ensure professional formatting
                if clean_text and clean_text[0].islower():
                    clean_text = clean_text[0].upper() + clean_text[1:]
                
                if clean_text and not clean_text[-1] in '.!?':
                    if len(clean_text.split()) >= 5:
                        clean_text += '.'
                
                # STEP 6: Final validation - must be detailed enough
                word_count = len(clean_text.split())
                if word_count < 6:  # Too short to be informative
                    continue
                
                cleaned_breakers.append(clean_text)
                
                # Stop at 6 items
                if len(cleaned_breakers) >= 6:
                    break
            
            if result_dict.get('risk_score'):
                result_dict['risk_score']['deal_breakers'] = cleaned_breakers
        
        # Custom JSON encoder for any remaining datetime/enum objects
        import datetime as dt
        from enum import Enum
        class DateTimeEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, (dt.datetime, dt.date)):
                    return obj.isoformat()
                if isinstance(obj, Enum):
                    return obj.value
                return super().default(obj)
        
        # Save analysis — offer_score/risk_tier only available for full/disclosure analyses
        _risk_dna = result_dict.get('risk_dna', {}) or {}
        _composite = float(_risk_dna.get('composite_score', 0) or 0) if isinstance(_risk_dna, dict) else 0
        _offer_score = round(100 - _composite) if _composite else None
        _risk_tier = (_risk_dna.get('risk_tier', 'UNKNOWN') if isinstance(_risk_dna, dict) else None) or ('address_only' if analysis_depth == 'address_only' else 'UNKNOWN')
        
        # 💰 Generate detailed repair cost breakdown — only when inspection data exists
        if analysis_depth != 'address_only' and result_dict.get('risk_score'):
            try:
                from repair_cost_estimator import estimate_repair_costs
                zip_match = None
                addr = result_dict.get('property_address', '')
                import re as _re
                from address_utils import extract_zip as _xz_est
                zip_match = _xz_est(addr) or None
                
                risk_score_data = result_dict.get('risk_score', {}) or {}
                # v5.89.338: the findings live at inspection_report.inspection_findings.
                # This used to read result_dict['findings'] — a key that never exists —
                # so the estimator always received an empty list, never itemized the
                # real findings, and (pre-.337) fell through to a score-based
                # fabrication. Only findings that passed the provenance gate are here.
                _insp_doc = result_dict.get('inspection_report') or {}
                _real_findings = [
                    f for f in (_insp_doc.get('inspection_findings') or [])
                    if isinstance(f, dict) and (f.get('description') or '').strip()
                ]
                repair_estimate = estimate_repair_costs(
                    zip_code=zip_match or '',
                    findings=_real_findings,
                    category_scores=risk_score_data.get('category_scores', []),
                    total_repair_low=risk_score_data.get('total_repair_cost_low', 0),
                    total_repair_high=risk_score_data.get('total_repair_cost_high', 0),
                    property_year_built=result_dict.get('year_built'),
                )
                result_dict['repair_estimate'] = repair_estimate
                logging.info(f"💰 Repair estimate attached: ${repair_estimate['total_low']:,.0f}–${repair_estimate['total_high']:,.0f} ({len(repair_estimate['breakdown'])} items)")

                # v5.87.82: Permit lookup for each repair category. Single
                # batched Claude call (90-day cached). Adds permit_findings
                # block to the analysis result with per-category permit
                # status, cost, and consequences.
                try:
                    from permit_lookup import lookup_permits
                    # Resolve jurisdiction robustly: (1) parse the address, which
                    # may or may not be comma-delimited, then (2) fall back to the
                    # ZIP to recover the state when the parse is incomplete. This
                    # avoids the "Unknown jurisdiction" degrade when the address
                    # isn't in the exact "St, City, ST 12345" shape.
                    _addr_str = (addr or '').strip()
                    _zip = zip_match or ''
                    if not _zip:
                        _zip = _xz_est(_addr_str)

                    # State: look for a standalone 2-letter state token anywhere
                    # in the address (handles "City, ST 12345" and "City ST 12345"
                    # and no-comma forms), else recover from the ZIP.
                    _state = ''
                    _state_tok = _re.search(r'\b([A-Z]{2})\b(?=\s*\d{5}|\s*$|,)', _addr_str)
                    if _state_tok:
                        _state = _state_tok.group(1)
                    if not _state and _zip:
                        try:
                            from state_disclosures import detect_state_from_zip
                            _state = detect_state_from_zip(_zip) or ''
                        except Exception:
                            pass

                    # City: best-effort from a comma-delimited address; the
                    # segment just before the state/zip tail. Blank is acceptable
                    # — the lookup can key on state + ZIP without it.
                    _city = ''
                    _parts = [p.strip() for p in _addr_str.split(',') if p.strip()]
                    if len(_parts) >= 3:
                        _city = _parts[-2]
                    elif len(_parts) == 2:
                        # "City ST 12345" tail in the 2nd part, or "Street, City"
                        _tail = _parts[-1]
                        _city = _re.sub(r'\b[A-Z]{2}\b.*$', '', _tail).strip() or _parts[0]

                    juris = {
                        'state': result_dict.get('state') or _state,
                        'county': result_dict.get('county') or '',
                        'city': result_dict.get('city') or _city,
                        'zip': _zip,
                    }
                    if not juris['state'] and not juris['zip']:
                        logging.warning(
                            "📋 Permit jurisdiction unresolved (no state/zip) "
                            f"from address={_addr_str[:60]!r}"
                        )
                    # v5.89.339: only categories that actually contain findings. Passing
                    # all eight produced "Foundation & Structure · permit status
                    # uncertain" and "0 of 9 repairs need permits" on a house with no
                    # foundation finding.
                    # v5.89.343: look up by TRADE line (the itemized breakdown), with the
                    # finding sentences attached, so the model answers "does caulking
                    # trim in Frisco need a permit" rather than "does roof_exterior".
                    _permit_items = [
                        {
                            'trade': b.get('trade'),
                            'category': b.get('system') or b.get('category'),
                            'system': b.get('system') or b.get('category'),
                            'severity': b.get('severity'),
                            'estimated_cost_low': b.get('low'),
                            'estimated_cost_high': b.get('high'),
                            'findings': b.get('findings') or [],
                        }
                        for b in (repair_estimate.get('breakdown') or [])
                        if isinstance(b, dict)
                    ]
                    permit_findings = lookup_permits(
                        repair_breakdown=_permit_items,
                        jurisdiction=juris,
                    )
                    result_dict['permit_findings'] = permit_findings
                    logging.info(
                        f"📋 Permit findings attached: ${permit_findings['total_low']:,}–"
                        f"${permit_findings['total_high']:,} permit fees, "
                        f"{permit_findings['cache_hits']} hits / "
                        f"{permit_findings['cache_misses']} misses"
                    )
                except Exception as permit_err:
                    logging.warning(f"📋 Could not generate permit findings: {permit_err}")
            except Exception as repair_err:
                logging.warning(f"💰 Could not generate repair estimate: {repair_err}")
        
        # v5.89.345: no commercial vendor name or URL leaves the server — not in the
        # stored row, not in the response, not in the cache.
        from vendor_scrub import scrub_result as _scrub
        result_dict = _scrub(result_dict)
        analysis = Analysis(
            property_id=property.id,
            user_id=current_user.id,
            status='completed',
            offer_score=_offer_score,
            risk_tier=_risk_tier,
            result_json=json.dumps(result_dict, cls=DateTimeEncoder),
            buyer_profile_json=json.dumps(buyer_profile_data)
        )
        db.session.add(analysis)
        
        # Update property
        property.status = 'completed'
        property.analyzed_at = datetime.utcnow()
        
        # Increment usage
        current_user.increment_usage()

        # v5.89.356: referrer credits are earned here, on the referee's first
        # completed analysis, not at signup.
        try:
            from referral_service import ReferralService as _RefSvc
            _RefSvc.award_on_first_analysis(current_user)
        except Exception as _ref_err:
            logging.warning(f"referral award skipped: {_ref_err}")
        
        # Decrement analysis credits — ATOMIC to prevent race conditions
        # CRITICAL: flush ORM changes first, then do raw SQL update to avoid session conflicts
        if current_user.analysis_credits > 0:
            db.session.flush()  # Flush analysis + property changes first
            
            rows_updated = User.query.filter(
                User.id == current_user.id,
                User.analysis_credits > 0
            ).update(
                {User.analysis_credits: User.analysis_credits - 1},
                synchronize_session=False  # Don't conflict with ORM session
            )
            
            if rows_updated == 0:
                db.session.rollback()
                return jsonify({'error': 'No analysis credits remaining'}), 402
            
            # AUTO-REFILL for developer accounts
            # Uses global _get('DEVELOPER_EMAILS')
            if current_user.email.lower() in _get('DEVELOPER_EMAILS'):
                User.query.filter(
                    User.id == current_user.id,
                    User.analysis_credits < 50
                ).update(
                    {User.analysis_credits: 500},
                    synchronize_session=False
                )
                logging.info("👑 DEVELOPER ACCOUNT: Auto-refilled credits to 500")
        
        db.session.commit()
        
        # ── ML Training Data Collection (fire-and-forget) ──
        try:
            from ml_data_collector import collect_training_data
            collect_training_data(
                analysis_id=analysis.id if analysis else 0,
                result_dict=result_dict,
                property_address=property_address or '',
                property_price=property_price or 0,
            )
        except Exception as ml_err:
            logging.warning(f"ML data collection skipped: {ml_err}")
        
        # CRITICAL: Add property_price to result_dict BEFORE validation (Bug #40 - $N/A fix)
        # Validation needs this to correctly validate the recommended_offer
        result_dict['property_price'] = property_price or buyer_profile_data.get('max_budget', 0)
        result_dict['property_address'] = property_address
        # Add offer_score to payload (100 - risk = quality score)
        # For address_only, offer_score stays None (set in result_dict already)
        if analysis_depth != 'address_only':
            _risk_dna = result_dict.get('risk_dna') or {}
            _composite = float(_risk_dna.get('composite_score', 0) or 0) if isinstance(_risk_dna, dict) else 0
            result_dict['offer_score'] = round(100 - _composite)
        logging.info(f"Added property_price to result_dict BEFORE validation: ${result_dict['property_price']:,}")
        
        # CRITICAL: Validate all output before sending to user
        # Validation expects full analysis structure — skip for address_only
        if analysis_depth != 'address_only':
            try:
                result_dict = validate_analysis_output(result_dict)
                logging.info("Analysis output validated successfully")
            except ValidationError as e:
                logging.warning(f"Validation warning: {e}")
                # Continue even if validation has warnings
        
        # CRITICAL: Detect and flag special property types (Bug #34, #38, #39)
        # Only run when documents are present
        if analysis_depth != 'address_only':
            result_dict = detect_and_flag_special_properties(
                result_dict,
                seller_disclosure_text,
                inspection_report_text
            )
        
        # CRITICAL: Calculate confidence score (transparency for users)
        # Skip for address_only — no documents to score confidence against
        if not cached_result and analysis_depth != 'address_only':
            confidence = confidence_scorer.calculate(
                analysis=result_dict,
                input_data={
                    'inspection': inspection_report_text,
                    'disclosure': seller_disclosure_text
                }
            )
            result_dict['confidence'] = confidence
            logging.info(f"Confidence score: {confidence['score']:.1f}% ({confidence['level']})")
            
            # Cache write happens AFTER market patching below — see deferred_cache_write flag
            _deferred_cache = True
        
        # CRITICAL: Ensure property metadata is in result (Bug #27 - $N/A display fix)
        # This applies to BOTH cached and non-cached results
        result_dict['property_id'] = property.id
        result_dict['analysis_id'] = analysis.id  # Needed for addendum, objection, calendar agentic actions

        # ── Input-quality confidence gate (v5.89.269) ─────────────────────────
        # A failed/degraded read must never masquerade as a defensible offer. Same
        # philosophy as the AVM gate: input quality flows through to output
        # confidence — SURFACED, not hidden. When a document was provided but
        # couldn't be read (garbled OCR, empty extraction — even after the vision
        # fallback), the findings and the offer built on it are unreliable, and the
        # report says so instead of presenting a confident number.
        try:
            _low, _lc_reasons = compute_input_confidence(
                has_disclosure, has_inspection,
                seller_disclosure_text, inspection_report_text)
            # v5.89.338: if the AI extractor could not read the inspection and the
            # keyword fallback produced the findings, say so — that path is far less
            # reliable and the buyer should know before negotiating on it.
            _extraction = ((result_dict.get('inspection_report') or {}).get('extraction_method')
                           if isinstance(result_dict.get('inspection_report'), dict) else None)
            if has_inspection and _extraction == 'rules_fallback':
                _low = True
                _lc_reasons.append(
                    "Our AI reader could not process the inspection report, so the findings "
                    "below came from a simpler keyword scan. Treat repair costs and the "
                    "offer math as rough until you re-run the analysis.")
            elif has_inspection and _extraction == 'ai_failed':
                # v5.89.355: the reader failed outright. No findings were extracted
                # and the offer below is asking price with nothing deducted.
                _low = True
                _lc_reasons.append(
                    "The inspection report could not be read. No findings were extracted, "
                    "so no repair costs are deducted and the offer below is not based on "
                    "the report. Re-run the analysis; if it fails again, contact support.")
            result_dict['low_confidence'] = _low
            result_dict['low_confidence_reasons'] = _lc_reasons
            if _low:
                logging.warning(
                    f"⚠️ Low-confidence analysis for {property_address}: {_lc_reasons}")
        except Exception as _lc_err:
            logging.warning(f"confidence gate skipped: {_lc_err}")
            result_dict.setdefault('low_confidence', False)
        
        # Ensure property price is present
        if 'property_price' not in result_dict or result_dict['property_price'] <= 0:
            result_dict['property_price'] = property_price or buyer_profile_data.get('max_budget', 0)
            result_dict['property_address'] = property_address
        
        logging.info(f"✅ Analysis complete - Price: ${result_dict.get('property_price', 0):,}")
        
        # 📄 ADD DOCUMENT EXTRACTS (v5.55.8 - Credibility feature)
        # Show users exactly what we found in their uploaded documents
        try:
            document_extracts = build_document_extracts(result_dict)
            result_dict['document_extracts'] = document_extracts
            logging.info(f"📄 Added {len(document_extracts['inspection_extracts'])} inspection + {len(document_extracts['disclosure_extracts'])} disclosure extracts")
        except Exception as extract_error:
            logging.warning(f"Could not add document extracts: {extract_error}")
        
        # 📧 Send analysis complete email (async-friendly, non-blocking)
        try:
            offer_strategy = result_dict.get('offer_strategy') or {}
            recommended_offer = offer_strategy.get('recommended_offer') if offer_strategy else None
            
            # OfferScore = 100 - risk_dna.composite_score (same formula as main analysis display)
            risk_dna = result_dict.get('risk_dna') or {}
            composite_score = float(risk_dna.get('composite_score', 0) or 0) if isinstance(risk_dna, dict) else 0
            offer_score = round(100 - composite_score) if composite_score else None
            
            # Only send if we have meaningful data (skip for address_only)
            if recommended_offer and property_price and analysis_depth != 'address_only':
                # v5.89.370: sent from a background thread -- the buyer's result
                # no longer waits on the email provider's round trip.
                _mail_args = (current_user.email, current_user.name or 'there', property_address,
                              offer_score, recommended_offer, property_price)
                _mail_pid = property.id
                _mail_app = current_app._get_current_object()

                def _send_complete_mail():
                    try:
                        with _mail_app.app_context():
                            send_analysis_complete(*_mail_args, property_id=_mail_pid)
                    except Exception as _me:
                        logging.warning(f"📧 Could not send analysis complete email: {_me}")

                import threading as _mail_threading
                _mail_threading.Thread(target=_send_complete_mail, daemon=True,
                                       name='analysis_mail').start()
                logging.info("📧 Analysis complete email queued")
        except Exception as email_error:
            # Don't fail the analysis if email fails
            logging.warning(f"📧 Could not send analysis complete email: {email_error}")
        

        # 📋 FLYWHEEL: Inspector loop-back notification
        # If this analysis was sourced from an inspector's report, notify the inspector
        try:
            _insp_report_id = (
                data.get('inspector_report_id') or
                request.args.get('inspector_report_id')
            )
            if _insp_report_id:
                from models import InspectorReport, Inspector, User as _User
                from flywheel_notifications import _send_inspector_loop_email
                _ir = InspectorReport.query.get(int(_insp_report_id))
                if _ir:
                    # Store the link on the analysis
                    analysis.inspector_report_id = _ir.id
                    db.session.commit()
                    # Queue the inspector notification email
                    _send_inspector_loop_email(
                        inspector_report=_ir,
                        result_dict=result_dict,
                        buyer_email=current_user.email,
                        savings=int(property_price - ((result_dict.get('offer_strategy') or {}).get('recommended_offer') or property_price)),
                    )
                    logging.info(f"📋 Inspector loop-back email queued for report {_ir.id}")
        except Exception as _insp_loop_err:
            logging.warning(f"📋 Inspector loop-back skipped: {_insp_loop_err}")

        # 🤖 INJECT RESEARCH DATA into response
        # This was collected from the parallel background thread (or run now for cached results)
        # Best available research data for fresh analyses
        _best_research = research_data or _fast_market_data
        if not cached_result and _best_research:
            result_dict['research_data'] = _best_research
            logging.info(f"🤖 Research data included ({_best_research.get('tools_succeeded', 0)} tools)")

            # ── FRESH ANALYSIS: patch market_context if intelligence didn't get it ──
            # analyze_property sets market_context only if market_intel succeeded internally.
            # If it's missing from the result, recompute it now from research_data.
            _mc_existing = (result_dict.get('offer_strategy') or {}).get('market_context') or {}
            if not _mc_existing.get('market_applied') and _best_research:
                _patch_source = _best_research
                try:
                    from market_intelligence import MarketIntelligenceEngine, apply_market_adjustment
                    _mi_engine = MarketIntelligenceEngine()
                    _prop_price = result_dict.get('property_price', 0) or 0
                    if _prop_price > 0 and (_patch_source or {}).get('tool_results'):
                        _market_intel = _mi_engine.from_research_data(
                            research_data=_patch_source,
                            asking_price=int(_prop_price),
                            address=property_address or '',
                        )
                        if _market_intel and _market_intel.data_quality != 'none':
                            result_dict['market_intelligence'] = _market_intel.to_dict()
                            _market_result = apply_market_adjustment(
                                (result_dict.get('offer_strategy') or {}).get('recommended_offer', _prop_price),
                                _prop_price,
                                _market_intel
                            )
                            if _market_result.get('market_applied'):
                                if 'offer_strategy' not in result_dict or result_dict['offer_strategy'] is None:
                                    result_dict['offer_strategy'] = {}
                                result_dict['offer_strategy']['market_context'] = {
                                    'market_applied': True,
                                    'market_temperature': _market_result.get('market_temperature', ''),
                                    'buyer_leverage': _market_result.get('buyer_leverage', ''),
                                    'estimated_value': _market_result.get('estimated_value', 0),
                                    'avg_dom': getattr(_market_intel.market, 'average_days_on_market', 0) if _market_intel.market else 0,
                                    'asking_vs_avm_pct': _market_result.get('asking_vs_avm_pct', 0),
                                    'comp_count': _market_result.get('comp_count', 0),
                                    'comp_median_price': _market_result.get('comp_median_price', 0),
                                    'comp_avg_dom': getattr(_market_intel, 'comp_avg_dom', 0),
                                    'comp_avg_price_per_sqft': getattr(_market_intel, 'comp_avg_price_per_sqft', 0),
                                    'asking_vs_comps_pct': getattr(_market_intel, 'asking_vs_comps_pct', 0),
                                    'market_adjustment_amount': _market_result.get('market_adjustment_amount', 0),
                                    'market_adjustment_pct': _market_result.get('market_adjustment_pct', 0),
                                    'market_rationale': _market_result.get('rationale', ''),
                                    'avm_range_low': getattr(_market_intel, 'value_range_low', 0),
                                    'avm_range_high': getattr(_market_intel, 'value_range_high', 0),
                                    'zip_code': getattr(_market_intel.market, 'zip_code', '') if _market_intel.market else '',
                                    'total_listings': getattr(_market_intel.market, 'total_listings', 0) if _market_intel.market else 0,
                                    'median_price_per_sqft': getattr(_market_intel.market, 'median_price_per_sqft', 0) if _market_intel.market else 0,
                                    'price_trend_pct': getattr(_market_intel.market, 'price_trend_pct', 0) if _market_intel.market else 0,
                                    'inventory_trend_pct': getattr(_market_intel.market, 'inventory_trend_pct', 0) if _market_intel.market else 0,
                                }
                                logging.warning(f"[MARKET] ✅ Fresh result patched post-analysis: temp={_market_result.get('market_temperature')} avm={_market_result.get('estimated_value')}")
                            else:
                                logging.warning(f"[MARKET] ⚠️ Fresh result: apply_market_adjustment returned market_applied=False avm={_market_intel.avm_price} comps={_market_intel.comp_count}")
                        else:
                            logging.warning(f"[MARKET] ⚠️ Fresh result: MarketIntelligence quality={getattr(_market_intel,'data_quality','none') if _market_intel else 'None'}")
                except Exception as _mi_fresh_err:
                    logging.warning(f"[MARKET] ⚠️ Fresh market patch failed: {_mi_fresh_err}")
        elif cached_result and property_address and len(property_address) >= 15:
            # Cached result — run research now and recompute market intelligence
            try:
                _ai_client = None
                try:
                    import anthropic as _anthropic
                    _api_key = os.environ.get('ANTHROPIC_API_KEY')
                    if _api_key:
                        _ai_client = _anthropic.Anthropic(api_key=_api_key)
                except Exception:
                    pass
                agent = PropertyResearchAgent(ai_client=_ai_client)
                research_data = agent.research(property_address)
                if research_data:
                    result_dict['research_data'] = research_data
                    logging.info(f"🤖 Research data (cached path) included: {research_data.get('tools_succeeded', 0)} tools")

                    # Recompute market_intelligence from fresh research data
                    try:
                        from market_intelligence import MarketIntelligenceEngine, apply_market_adjustment
                        _mi_engine = MarketIntelligenceEngine()
                        _prop_price = result_dict.get('property_price', 0) or 0
                        if research_data.get('tool_results') and _prop_price > 0:
                            _market_intel = _mi_engine.from_research_data(
                                research_data=research_data,
                                asking_price=int(_prop_price),
                                address=property_address,
                            )
                            if _market_intel and _market_intel.data_quality != 'none':
                                result_dict['market_intelligence'] = _market_intel.to_dict()
                                # Also patch market_context into offer_strategy
                                _market_result = apply_market_adjustment(
                                    (result_dict.get('offer_strategy') or {}).get('recommended_offer', _prop_price),
                                    _prop_price,
                                    _market_intel
                                )
                                if _market_result.get('market_applied'):
                                    if 'offer_strategy' not in result_dict:
                                        result_dict['offer_strategy'] = {}
                                    result_dict['offer_strategy']['market_context'] = {
                                        'market_applied': True,
                                        'market_temperature': _market_result.get('market_temperature', ''),
                                        'buyer_leverage': _market_result.get('buyer_leverage', ''),
                                        'estimated_value': _market_result.get('estimated_value', 0),
                                        'avg_dom': getattr(_market_intel.market, 'average_days_on_market', 0) if _market_intel.market else 0,
                                        'asking_vs_avm_pct': _market_result.get('asking_vs_avm_pct', 0),
                                        'comp_count': _market_result.get('comp_count', 0),
                                        'comp_median_price': _market_result.get('comp_median_price', 0),
                                        'market_rationale': _market_result.get('rationale', ''),
                                    }
                                    logging.warning(f"[MARKET] ✅ Cached result patched: temp={_market_result.get('market_temperature')} avm={_market_result.get('estimated_value')}")
                    except Exception as _mi_err:
                        logging.warning(f"[MARKET] Market recompute for cached result failed: {_mi_err}")
            except Exception as re:
                logging.warning(f"🤖 Research for cached result failed: {re}")

        # ── Deferred cache write — now that market_context is patched in ──
        if not cached_result and 'cache_key' in dir() and cache_key:
            try:
                cache.set(
                    cache_key=cache_key,
                    analysis=result_dict,
                    property_address=property_address,
                    asking_price=property_price or buyer_profile_data.get('max_budget', 0)
                )
                logging.info(f"💾 Cached analysis (with market data) property_price: ${result_dict.get('property_price',0):,}")
            except Exception as _cache_err:
                logging.warning(f"💾 Cache write failed (non-fatal): {_cache_err}")

        # 🆓 FREE TIER GATING (v5.59.33)
        # If user has never paid (no stripe_customer_id) and is not a developer, gate premium sections
        # Uses global _get('DEVELOPER_EMAILS')
        dev_emails = _get('DEVELOPER_EMAILS')
        is_developer = current_user.email.lower() in dev_emails
        is_free_tier = not bool(current_user.stripe_customer_id) and not is_developer
        result_dict['is_free_tier'] = is_free_tier
        if is_free_tier:
            logging.info(f"🆓 Free tier analysis for {current_user.email} — premium sections will be gated in frontend")
        
        # Track analysis completion (skip test accounts)
        try:
            from funnel_tracker import track, TEST_EMAIL_DOMAINS
            if not any(current_user.email.endswith(d) for d in TEST_EMAIL_DOMAINS):
                track('analysis_complete', user_id=current_user.id, metadata={
                    'address': result_dict.get('property_address', '')[:100],
                    'risk_score': result_dict.get('risk_score'),
                    'is_free_tier': is_free_tier,
                })
        except Exception:
            pass
        
        # Phase 1d (flagged OFF by default): attach checklist-driven reasoning.
        # Additive — never alters existing result fields, never raises.
        try:
            from reasoning.report_bridge import attach_reasoning_if_enabled
            _addr_for_reasoning = (result_dict.get('property_address')
                                   or (data.get('property_address') if isinstance(data, dict) else '')
                                   or '')
            # No CA/SFH assumption: derive jurisdiction path + property type from
            # the research profile (authoritative) with address fallback — via the
            # shared, unit-tested resolver so this wiring isn't untested inline glue.
            from jurisdiction_resolver import resolve_report_jurisdiction
            _rj = resolve_report_jurisdiction(
                result_dict, address=_addr_for_reasoning,
                document_text=locals().get('document_text'))
            _jur_path = _rj['jurisdiction']
            _prop_type = _rj['property_type']
            _reasoning_zip = _rj['zip_code']
            _reasoning_year = _rj['year_built']
            attach_reasoning_if_enabled(
                result_dict,
                jurisdiction=_jur_path,
                property_type=_prop_type,
                tds_field_state=(_reasoning_tds_field_state or
                                 (data.get('tds_field_state') if isinstance(data, dict) else None)),
                inspection_readings=_reasoning_inspection_readings,
                disclosure_readings=_reasoning_disclosure_readings,
                zip_code=_reasoning_zip,
                property_year_built=_reasoning_year,
                analysis_id=result_dict.get('analysis_id'),
                property_id=result_dict.get('property_id'),
            )
        except Exception:
            pass

        from vendor_scrub import scrub_result as _scrub2
        result_dict = _scrub2(result_dict)   # research_data / market patches were added after the store
        resp = jsonify(result_dict)
        # Emit job ID so frontend can connect SSE for progress replay
        try:
            resp.headers['X-Job-Id'] = sse_job_id
        except Exception:
            pass
        return resp
        
    except Exception as e:
        db.session.rollback()
        import traceback
        tb = traceback.format_exc()
        logging.error(f"❌ Analysis error: {e}")
        logging.error(f'Internal error traceback:\n{tb}')
        return jsonify({'error': 'An internal error occurred. Please try again.', 'detail': str(e), 'traceback': tb}), 500


def build_document_extracts(result_dict):
    """Pick the inspection findings and disclosure red flags quoted in the report.

    Returns {'inspection_extracts': [...], 'disclosure_extracts': [...]}, read by the
    printed/PDF report (static/app.html, documentExtracts). Sections of result_dict
    that are missing or None contribute nothing (v5.89.361).
    """
    document_extracts = {
        'inspection_extracts': [],
        'disclosure_extracts': []
    }

    # v5.59.10: Filter out parsing artifacts from document extracts
    import re as _re
    _extract_garbage_patterns = _re.compile(
        r'(?i)'
        r'^FINDINGS\s*:\s*None|'           # Section header "FINDINGS: None"
        r'MAJOR CONCERNS\s*:\s*\d|'        # Section header "MAJOR CONCERNS: 1"
        r'MINOR CONCERNS\s*:\s*\d|'        # Section header "MINOR CONCERNS: 3"
        r'^SECTION\s*\d|'                   # "SECTION 4"
        r'^PAGE\s*\d|'                      # "PAGE 12"
        r'^N/?A$|'                          # "N/A" or "NA" as sole content
        r'^None$|'                          # "None" as sole content
        r'^not applicable$|'               # "not applicable"
        r'^\d+\s*$|'                        # Just a number
        r'TRANSPARENCY CONCERN|'           # AI commentary leak
        r'DISCLOSURE (ISSUE|CONCERN)|'     # AI commentary leak
        r'^(CRITICAL|MAJOR|MODERATE|MINOR)\s*[-:]?\s*$'  # Bare severity labels
    )
    # Separate case-sensitive check for ALL-CAPS headers
    _allcaps_pattern = _re.compile(r'^[A-Z\s:,\-]{10,}$')

    def _is_valid_extract(text):
        """Return True if this looks like a real finding, not a parsing artifact"""
        if not text or not isinstance(text, str):
            return False
        text = text.strip()
        if len(text) < 5:
            return False
        if _extract_garbage_patterns.search(text):
            return False
        if _allcaps_pattern.match(text):
            return False
        return True

    # Extract key inspection findings with source quotes
    _rs2 = result_dict.get('risk_score') or {}
    if isinstance(_rs2, dict) and _rs2.get('category_scores'):
        for cat in _rs2['category_scores']:
            if not isinstance(cat, dict):
                continue
            if cat.get('key_issues'):
                for issue in cat.get('key_issues', [])[:3]:  # Top 3 per category
                    if _is_valid_extract(issue):
                        document_extracts['inspection_extracts'].append({
                            'category': cat.get('category', 'Unknown'),
                            'finding': issue,
                            'cost_from_document': not cat.get('costs_are_estimates', True)
                        })

    # Extract disclosed items from transparency report
    # v5.89.361: transparency_report is present but None when no seller
    # disclosure was supplied (v5.89.121). `'transparency_report' in
    # result_dict` was True, tr.get() then raised, and the caller dropped ALL
    # extracts, so the printed report lost its inspection findings too.
    tr = result_dict.get('transparency_report')
    if isinstance(tr, dict):
        if tr.get('red_flags'):
            for flag in tr['red_flags'][:5]:  # Top 5 red flags
                if flag.get('evidence'):
                    evidence = flag['evidence']
                    if isinstance(evidence, list):
                        evidence = '; '.join(evidence[:2])
                    document_extracts['disclosure_extracts'].append({
                        'flag': flag.get('description', ''),
                        'evidence': evidence[:200] if evidence else '',
                        'source_page': flag.get('disclosure_page') or flag.get('inspection_page')
                    })
    return document_extracts
