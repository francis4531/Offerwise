"""
OfferWise Intelligence System - Master Integration
Complete pipeline from PDF documents to actionable insights
"""

from model_config import SONNET
from typing import Callable, Dict, Any, Optional, List
from dataclasses import dataclass, asdict
import json
import logging
import os  # For ANTHROPIC_API_KEY environment variable
import time
from datetime import datetime  # For dynamic analysis dates

from document_parser import DocumentParser, PropertyDocument
from cross_reference_engine import CrossReferenceEngine, CrossReferenceReport
from optimized_hybrid_cross_reference import OptimizedHybridCrossReferenceEngine  # 🚀 OPTIMIZED: 6x faster
from risk_scoring_model import RiskScoringModel, PropertyRiskScore, BuyerProfile
from strategic_options import StrategicOptionsGenerator
from analysis_ai_helper import AnalysisAIHelper
from property_risk_dna import PropertyRiskDNAEncoder, PropertyRiskDNA
from transparency_scorer import SellerTransparencyScorer, TransparencyReport
from predictive_engine import PredictiveIssueEngine, IssuePrediction

logger = logging.getLogger(__name__)


# ============================================================================
# BUYER CONCERN DETECTION - Enhanced Pattern Matching
# ============================================================================

@dataclass
class BuyerConcerns:
    """Structured buyer concerns extracted from free-text input"""
    primary_concerns: List[str]  # Main systems/topics they care about
    sentiment: str  # 'aggressive', 'conservative', 'balanced', 'anxious'
    risk_tolerance: str  # 'very_low', 'low', 'medium', 'high'
    has_past_trauma: bool  # Previous bad experience
    has_budget_constraint: bool  # Mentions budget/afford
    has_safety_concern: bool  # Kids, family, health
    has_trust_issue: bool  # Seller dishonesty concern
    has_time_pressure: bool  # Fear of losing to another buyer
    emotional_weight: str  # 'low', 'medium', 'high'
    raw_text: str  # Original input


# Comprehensive concern patterns
CONCERN_PATTERNS = {
    'foundation': {
        'keywords': ['foundation', 'structural', 'basement', 'cracks', 'settling', 'support beam', 
                    'load bearing', 'sinking', 'shifting', 'pier', 'footing'],
        'priority': 'critical',
        'related_systems': ['structural', 'basement']
    },
    'roof': {
        'keywords': ['roof', 'shingle', 'leak', 'water damage', 'attic', 'gutter', 'flashing',
                    'ice dam', 'roofing', 'soffit', 'fascia'],
        'priority': 'high',
        'related_systems': ['roofing', 'water intrusion']
    },
    'hvac': {
        'keywords': ['hvac', 'heating', 'cooling', 'furnace', 'ac', 'air conditioning', 
                    'heat pump', 'boiler', 'ductwork', 'thermostat', 'temperature'],
        'priority': 'high',
        'related_systems': ['hvac', 'mechanical']
    },
    'mold': {
        'keywords': ['mold', 'mildew', 'moisture', 'damp', 'humidity', 'musty', 'fungus',
                    'water stain', 'condensation'],
        'priority': 'critical',
        'related_systems': ['mold', 'moisture', 'air quality']
    },
    'electrical': {
        'keywords': ['electrical', 'wiring', 'panel', 'breaker', 'outlet', 'circuit', 
                    'fuse box', 'grounding', 'voltage', 'power'],
        'priority': 'high',
        'related_systems': ['electrical']
    },
    'plumbing': {
        'keywords': ['plumbing', 'pipes', 'water', 'sewer', 'drain', 'leak', 'fixture',
                    'water heater', 'septic', 'well', 'pressure'],
        'priority': 'medium',
        'related_systems': ['plumbing', 'water']
    },
    'pest': {
        'keywords': ['termite', 'pest', 'insect', 'rodent', 'infestation', 'bug', 'ant',
                    'carpenter ant', 'wood damage', 'droppings'],
        'priority': 'high',
        'related_systems': ['pest', 'wood damage']
    },
    'safety': {
        'keywords': ['safety', 'kids', 'children', 'family', 'dangerous', 'hazard', 'child',
                    'baby', 'toddler', 'safe', 'secure'],
        'priority': 'critical',
        'related_systems': ['safety', 'health']
    },
    'health': {
        'keywords': ['health', 'asthma', 'allergies', 'sick', 'medical', 'breathing',
                    'respiratory', 'illness'],
        'priority': 'critical',
        'related_systems': ['health', 'air quality', 'mold']
    }
}

# Sentiment/attitude patterns
SENTIMENT_PATTERNS = {
    'aggressive': ['lose', 'losing', 'miss', 'another buyer', 'competitive', 'perfect', 
                  'dream', 'must have', 'ideal', 'rare', 'unique'],
    'conservative': ['overpay', 'too much', 'overvalue', 'expensive', 'not worth', 
                    'rip off', 'scam', 'regret'],
    'anxious': ['worried', 'scared', 'terrified', 'nervous', 'afraid', 'fear', 
               'anxiety', 'stress', 'overwhelmed'],
    'budget_constrained': ['budget', 'afford', 'expensive', 'costs', 'money', 'tight',
                          'limited', 'broke', 'savings', 'financial'],
    'past_trauma': ['last house', 'previous', 'before', 'happened to me', 'last time',
                   'burned', 'lesson', 'uncle', 'friend', 'heard about'],
    'trust_issues': ['lied', 'lying', 'hiding', 'dishonest', 'undisclosed', 'concealed',
                    'truth', 'honest', 'disclosure', 'transparency'],
    'time_pressure': ['fast', 'quickly', 'soon', 'deadline', 'urgent', 'immediately',
                     'limited time']
}


def analyze_buyer_concerns_with_ai(buyer_input: str, anthropic_api_key: str) -> Optional[Dict[str, Any]]:
    """
    Use Claude API to deeply understand buyer's concerns with nuanced analysis.
    
    Args:
        buyer_input: Free-form text from buyer
        anthropic_api_key: Anthropic API key
        
    Returns:
        Structured dict with rich analysis, or None if API fails
    """
    if not buyer_input or not anthropic_api_key:
        return None
    
    try:
        import anthropic

        prompt = f"""Analyze this buyer's main concerns about a property they're considering.

BUYER INPUT: "{buyer_input}"

Return ONLY valid JSON (no markdown):
{{
  "primary_concerns": ["foundation", "roof", etc],
  "sentiment": "aggressive|conservative|anxious|balanced|conflicted",
  "risk_tolerance": "very_low|low|medium|high",
  "has_past_trauma": true|false,
  "has_budget_constraint": true|false,
  "emotional_weight": "low|medium|high",
  "key_priorities": ["top priority 1", "top priority 2"],
  "recommended_focus": "what analysis should emphasize"
}}

Valid concerns: foundation, roof, hvac, mold, electrical, plumbing, pest, safety, health, budget, seller_honesty"""

        _t0 = time.time()
        message = None

        # ── Anthropic Claude (sole provider) ──────────────────────
        try:
            client = anthropic.Anthropic(api_key=anthropic_api_key)
            message = client.messages.create(
                model=SONNET,
                max_tokens=1000,
                temperature=0,
                messages=[{"role": "user", "content": prompt}]
            )
        except Exception as _ae:
            # Claude is the sole AI provider — no cross-provider fallback.
            logging.error(f"Anthropic call failed for buyer concern analysis: {_ae}")
            return None

        try:
            try:
                from app import app as _ow_app, db as _ow_db
            except Exception:
                _ow_app, _ow_db = None, None
            from ai_cost_tracker import track_ai_call as _track
            _track(message, "offer-strategy", (time.time() - _t0) * 1000, db=_ow_db, app=_ow_app)
        except Exception:
            pass
        
        # Extract JSON from response
        response_text = message.content[0].text.strip()
        
        # Remove markdown code blocks if present
        if response_text.startswith('```'):
            # Find first { and last }
            start = response_text.find('{')
            end = response_text.rfind('}')
            if start != -1 and end != -1:
                response_text = response_text[start:end+1]
        
        # Parse JSON
        analysis = json.loads(response_text)
        
        logging.info("=" * 80)
        logging.info("🤖 AI-POWERED CONCERN ANALYSIS SUCCESS")
        logging.info(f"   Primary concerns: {analysis.get('primary_concerns', [])}")
        logging.info(f"   Sentiment: {analysis.get('sentiment', 'unknown')}")
        logging.info(f"   Key insight: {analysis.get('specific_details', {}).get('why_they_care', 'N/A')}")
        logging.info("=" * 80)
        
        return analysis
        
    except Exception as e:
        logging.warning(f"⚠️ AI concern analysis failed: {e}")
        logging.warning("   Falling back to keyword matching...")
        return None


def detect_buyer_concerns(buyer_input: str, anthropic_api_key: Optional[str] = None) -> BuyerConcerns:
    """
    Enhanced buyer concern detection using AI + keyword matching.
    
    Args:
        buyer_input: Free-form text from buyer about their concerns
        anthropic_api_key: Optional API key for AI analysis (Phase 2)
        
    Returns:
        Structured BuyerConcerns object with detected patterns
    """
    if not buyer_input:
        return BuyerConcerns(
            primary_concerns=[],
            sentiment='balanced',
            risk_tolerance='medium',
            has_past_trauma=False,
            has_budget_constraint=False,
            has_safety_concern=False,
            has_trust_issue=False,
            has_time_pressure=False,
            emotional_weight='low',
            raw_text=''
        )
    
    # 🤖 PHASE 2: TRY AI ANALYSIS FIRST
    ai_analysis = None
    if anthropic_api_key:
        logging.info("🤖 Attempting AI-powered concern analysis...")
        ai_analysis = analyze_buyer_concerns_with_ai(buyer_input, anthropic_api_key)
    
    # If AI analysis succeeded, use it as primary source
    if ai_analysis:
        logging.info("✅ Using AI analysis as primary source")
        
        # Extract from AI analysis
        detected_concerns = ai_analysis.get('primary_concerns', [])
        sentiment = ai_analysis.get('sentiment', 'balanced')
        risk_tolerance = ai_analysis.get('risk_tolerance', 'medium')
        has_past_trauma = ai_analysis.get('has_past_trauma', False)
        has_budget_constraint = ai_analysis.get('has_budget_constraint', False)
        has_safety_concern = ai_analysis.get('has_safety_concern', False)
        has_trust_issue = ai_analysis.get('has_trust_issue', False)
        has_time_pressure = ai_analysis.get('has_time_pressure', False)
        emotional_weight = ai_analysis.get('emotional_weight', 'low')
        
        # Still run keyword detection to catch anything AI might have missed
        text_lower = buyer_input.lower()
        keyword_concerns = []
        for concern_type, patterns in CONCERN_PATTERNS.items():
            if any(keyword in text_lower for keyword in patterns['keywords']):
                if concern_type not in detected_concerns:
                    keyword_concerns.append(concern_type)
        
        # Merge keyword findings with AI findings
        if keyword_concerns:
            logging.info(f"   📋 Keyword detection found additional concerns: {', '.join(keyword_concerns)}")
            detected_concerns.extend(keyword_concerns)
        
    else:
        # 📋 FALLBACK: KEYWORD MATCHING (Phase 1)
        logging.info("📋 Using keyword matching (AI unavailable or failed)")
        
        text_lower = buyer_input.lower()
        
        # Detect system-specific concerns
        detected_concerns = []
        for concern_type, patterns in CONCERN_PATTERNS.items():
            if any(keyword in text_lower for keyword in patterns['keywords']):
                detected_concerns.append(concern_type)
                logging.info(f"   Detected concern: {concern_type}")
        
        # Detect sentiment/attitude
        sentiment_scores = {}
        for sentiment_type, keywords in SENTIMENT_PATTERNS.items():
            score = sum(1 for keyword in keywords if keyword in text_lower)
            if score > 0:
                sentiment_scores[sentiment_type] = score
        
        # Determine primary sentiment
        if sentiment_scores:
            primary_sentiment = max(sentiment_scores, key=sentiment_scores.get)
            # Map to simplified categories
            if primary_sentiment in ['aggressive', 'time_pressure']:
                sentiment = 'aggressive'
            elif primary_sentiment == 'conservative':
                sentiment = 'conservative'
            elif primary_sentiment == 'anxious':
                sentiment = 'anxious'
            else:
                sentiment = 'balanced'
        else:
            sentiment = 'balanced'
        
        # Determine risk tolerance
        if 'safety' in detected_concerns or 'health' in detected_concerns:
            risk_tolerance = 'very_low'
        elif sentiment == 'anxious' or 'budget_constrained' in sentiment_scores:
            risk_tolerance = 'low'
        elif sentiment == 'aggressive':
            risk_tolerance = 'high'
        else:
            risk_tolerance = 'medium'
        
        # Detect specific flags
        has_past_trauma = 'past_trauma' in sentiment_scores
        has_budget_constraint = 'budget_constrained' in sentiment_scores
        has_safety_concern = 'safety' in detected_concerns or 'health' in detected_concerns
        has_trust_issue = 'trust_issues' in sentiment_scores
        has_time_pressure = 'time_pressure' in sentiment_scores
        
        # Calculate emotional weight
        emotion_indicators = sum([
            has_past_trauma,
            has_safety_concern,
            has_trust_issue,
            'anxious' in sentiment_scores,
            len(detected_concerns) > 2  # Multiple concerns = high emotion
        ])
        
        if emotion_indicators >= 3:
            emotional_weight = 'high'
        elif emotion_indicators >= 1:
            emotional_weight = 'medium'
        else:
            emotional_weight = 'low'
    
    concerns = BuyerConcerns(
        primary_concerns=detected_concerns,
        sentiment=sentiment,
        risk_tolerance=risk_tolerance,
        has_past_trauma=has_past_trauma,
        has_budget_constraint=has_budget_constraint,
        has_safety_concern=has_safety_concern,
        has_trust_issue=has_trust_issue,
        has_time_pressure=has_time_pressure,
        emotional_weight=emotional_weight,
        raw_text=buyer_input
    )
    
    # Log summary
    logging.info("=" * 80)
    logging.info("🎯 BUYER CONCERN ANALYSIS")
    logging.info(f"   Primary concerns: {', '.join(detected_concerns) if detected_concerns else 'None detected'}")
    logging.info(f"   Sentiment: {sentiment}")
    logging.info(f"   Risk tolerance: {risk_tolerance}")
    logging.info(f"   Emotional weight: {emotional_weight}")
    if has_past_trauma:
        logging.info("   ⚠️  Past trauma detected")
    if has_safety_concern:
        logging.info("   ⚠️  Safety concern (high priority)")
    if has_budget_constraint:
        logging.info("   💰 Budget constraint mentioned")
    logging.info("=" * 80)
    
    return concerns


def _reserve_from_predicted_issues(predicted_issues) -> float:
    """The hidden-issue reserve = the itemized sum of the predicted-hidden-issue
    list the report shows the buyer. Each prediction contributes the midpoint of
    its cost range (the natural 'budget for this' figure); most_likely is used
    when a range isn't available. Robust to dicts or IssuePrediction objects and
    to missing/None fields. Returns 0.0 when there are no predictions — we never
    reserve for issues we can't name.

    This is the single source of truth for the reserve dollar amount, so the
    offer math ("Hidden-issue reserve −$X") and the itemized reserve section
    reconcile by construction — never a flat percentage of asking price.
    """
    if not predicted_issues:
        return 0.0

    def _num(v):
        try:
            f = float(v)
            return f if f == f and f >= 0 else 0.0  # reject NaN/negatives
        except (TypeError, ValueError):
            return 0.0

    def _get(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    total = 0.0
    for p in predicted_issues:
        low = _num(_get(p, 'estimated_cost_low'))
        high = _num(_get(p, 'estimated_cost_high'))
        if low or high:
            # midpoint of the range; if only one bound is present, use it
            total += (low + high) / 2 if (low and high) else (low or high)
        else:
            total += _num(_get(p, 'estimated_cost_most_likely'))
    return round(total)


@dataclass
class PropertyAnalysis:
    """Complete property analysis output"""
    property_address: str
    analysis_date: str
    
    # Document intelligence
    seller_disclosure: PropertyDocument
    inspection_report: PropertyDocument
    
    # Cross-reference analysis
    cross_reference: CrossReferenceReport
    
    # Risk scoring
    risk_score: PropertyRiskScore
    
    # Buyer-specific outputs
    offer_strategy: Dict[str, Any]
    inspection_priorities: Dict[str, Any]
    negotiation_strategy: Dict[str, Any]
    decision_framework: Dict[str, Any]
    strategic_options: List[Dict[str, Any]]  # Property-specific buyer strategies
    
    # 🚀 BILLION-DOLLAR INNOVATIONS
    risk_dna: Optional[Any] = None  # PropertyRiskDNA signature
    transparency_report: Optional[Any] = None  # Seller honesty analysis
    predicted_issues: Optional[List[Any]] = None  # Hidden/future issue predictions
    market_benchmarks: Optional[Dict[str, Any]] = None  # Comparison to similar properties
    buyer_concerns: Optional[BuyerConcerns] = None  # 🎯 Enhanced buyer concern detection
    external_verifications: Optional[List[Dict[str, Any]]] = None  # 🤖 Government records vs seller claims
    market_intelligence: Optional[Dict[str, Any]] = None  # 📊 Phase 2: Market context (comps, DOM, trends)
    hybrid_ai: Optional[Dict[str, Any]] = None  # 🧠 AI Intelligence Layer: LLM-enhanced findings, contradictions, cost context


class OfferWiseIntelligence:
    """
    Master intelligence system that orchestrates all analysis components.
    
    This is what replaces "just asking ChatGPT" with structured, quantified,
    reproducible analysis.
    """
    
    def __init__(self):
        self.parser = DocumentParser()
        
        # 🚀 NEW: Ultra-Fast Cross-Reference Engine
        # Try to initialize with AI enhancement, but use FAST rules engine either way
        anthropic_api_key = os.environ.get('ANTHROPIC_API_KEY')
        self.anthropic_api_key = anthropic_api_key  # Store for buyer concern analysis
        
        # Import the FAST engine
        try:
            from fast_cross_reference_engine import FastCrossReferenceEngine
            fast_engine_available = True
        except ImportError:
            fast_engine_available = False
            logger.warning("⚠️ FastCrossReferenceEngine not found, using standard engine")
        
        if anthropic_api_key and fast_engine_available:
            logger.info("=" * 80)
            logger.info("🚀 CROSS-REFERENCE: Using ULTRA-FAST hybrid (15x faster rules + AI)")
            logger.info("=" * 80)
            # Use fast engine with AI enhancement
            from optimized_hybrid_cross_reference import OptimizedHybridCrossReferenceEngine
            self.cross_ref_engine = OptimizedHybridCrossReferenceEngine(
                anthropic_api_key=anthropic_api_key,
                enable_ai=True
            )
            # Replace its slow rules engine with fast one
            self.cross_ref_engine.rules_engine = FastCrossReferenceEngine()
        elif fast_engine_available:
            logger.info("=" * 80)
            logger.info("🚀 CROSS-REFERENCE: Using FAST rules-only (15x faster)")
            logger.info("⚠️ ANTHROPIC_API_KEY not set - AI enhancement disabled")
            logger.info("=" * 80)
            self.cross_ref_engine = FastCrossReferenceEngine()
        elif anthropic_api_key:
            logger.warning("=" * 80)
            logger.warning("⚠️ CROSS-REFERENCE: Using hybrid but SLOW rules engine")
            logger.warning("⚠️ FastCrossReferenceEngine not available")
            logger.warning("=" * 80)
            self.cross_ref_engine = OptimizedHybridCrossReferenceEngine(
                anthropic_api_key=anthropic_api_key,
                enable_ai=True
            )
        else:
            logger.warning("=" * 80)
            logger.warning("⚠️ CROSS-REFERENCE: Using SLOW rules-only mode")
            logger.warning("⚠️ Both FastCrossReferenceEngine and ANTHROPIC_API_KEY unavailable")
            logger.warning("=" * 80)
            self.cross_ref_engine = CrossReferenceEngine()
        
        self.risk_model = RiskScoringModel()
        self.options_generator = StrategicOptionsGenerator()
        self.ai_helper = AnalysisAIHelper()  # Phase 1: AI enhancements
        
        # 🚀 BILLION-DOLLAR INNOVATIONS
        self.dna_encoder = PropertyRiskDNAEncoder()  # Innovation #1: Risk DNA
        self.transparency_scorer = SellerTransparencyScorer()  # Innovation #2: Transparency
        self.predictive_engine = PredictiveIssueEngine()  # Innovation #3: Predictions
        
        logger.info("🧬 Property Risk DNA Encoder initialized")
        logger.info("🔍 Transparency Scorer initialized")
        logger.info("🔮 Predictive Engine initialized")
    
    def analyze_property(
        self,
        seller_disclosure_text: str,
        inspection_report_text: str,
        property_price: float,
        buyer_profile: BuyerProfile,
        property_address: Optional[str] = None,
        research_data: Optional[dict] = None,
        research_resolver: Optional[Callable[[], Optional[dict]]] = None,
        progress_callback: Optional[Callable[[str, str, int], None]] = None,
    ) -> PropertyAnalysis:
        """
        Complete end-to-end property analysis.
        
        Args:
            seller_disclosure_text: Raw text from seller disclosure PDF
            inspection_report_text: Raw text from inspection report PDF (includes [PHOTO: ...] descriptions from vision extraction)
            property_price: Asking or offer price
            buyer_profile: Buyer's preferences and constraints
            property_address: Property address (optional)
            research_data: External research from Property Research Agent (optional)
            research_resolver: Optional zero-arg callable returning research_data.
                Called once, after document parsing and the cross-reference (the
                first steps that need it), so the research agent runs in parallel
                with the document work instead of before it. Overrides
                research_data when it returns a value.
            progress_callback: Optional fn(stage, message, pct) called as each
                real stage starts, for the buyer's progress bar. Never raises.

        Returns:
            PropertyAnalysis with all insights
        """
        
        # ⏱️  PERFORMANCE TRACKING
        import time
        start_time = time.time()
        timing = {}
        
        import logging
        logging.info(f"📊 analyze_property called: {property_address}, price=${property_price}")
        
        # 🎯 PHASE 0: DETECT BUYER CONCERNS
        # Analyze buyer's free-text input to understand their priorities
        def _progress(stage, message, pct):
            if progress_callback is None:
                return
            try:
                progress_callback(stage, message, pct)
            except Exception:
                pass

        _progress('parsing', 'Reading the seller disclosure...', 10)
        logger.info("🎯 Analyzing buyer concerns...")
        t0 = time.time()
        # v5.89.355: keyword detection only. The Sonnet call that used to run
        # here produced primary_concerns that reached a log line and nothing
        # else (v5.89.250 removed them from the price). One fewer model call
        # per analysis.
        buyer_concerns = detect_buyer_concerns(buyer_profile.biggest_regret, None)
        timing['buyer_concerns'] = time.time() - t0
        
        # ✨ PHASE 1: FIX OCR ERRORS BEFORE PARSING
        # Step 0: Check and fix OCR quality
        logger.info("📄 Checking OCR quality...")
        t0 = time.time()
        disclosure_quality = self.ai_helper._ocr_quality_score(seller_disclosure_text)
        inspection_quality = self.ai_helper._ocr_quality_score(inspection_report_text)
        timing['ocr_quality_check'] = time.time() - t0
        
        logger.info(f"  Disclosure OCR quality: {disclosure_quality:.1%}")
        logger.info(f"  Inspection OCR quality: {inspection_quality:.1%}")
        
        # SMART OCR FIXING (v5.35.0):
        # Only fix documents in the "sweet spot" where OCR fixing helps:
        # - Quality >= 0.95: Digital PDFs, already excellent, skip fixing (saves 8-15s!)
        # - Quality 0.50-0.95: Scanned with some OCR errors, worth fixing
        # - Quality < 0.50: Too corrupted, likely formatting issues not OCR, skip fixing
        # This prevents wasting 15+ seconds fixing digital PDFs that don't need it!
        
        # Fix OCR errors if quality is in the "sweet spot" (0.50 - 0.95)
        # - Quality >= 0.95: Already good, no fixing needed
        # - Quality 0.50-0.95: Likely has fixable OCR errors, worth fixing
        # - Quality < 0.50: Too corrupted, not OCR errors but formatting issues, skip
        
        if 0.50 <= disclosure_quality < 0.95 and self.ai_helper.enabled:
            logger.info(f"  🔧 Fixing disclosure OCR errors (quality: {disclosure_quality:.1%})...")
            t0 = time.time()
            seller_disclosure_text = self.ai_helper.fix_ocr_errors(seller_disclosure_text)
            timing['fix_disclosure_ocr'] = time.time() - t0
        else:
            timing['fix_disclosure_ocr'] = 0
            if disclosure_quality >= 0.95:
                logger.info(f"  ✅ Disclosure quality excellent ({disclosure_quality:.1%}), skipping OCR fix")
            elif disclosure_quality < 0.50:
                logger.info(f"  ⚠️  Disclosure quality very low ({disclosure_quality:.1%}), likely not OCR errors, skipping")
        
        if 0.50 <= inspection_quality < 0.95 and self.ai_helper.enabled:
            logger.info(f"  🔧 Fixing inspection OCR errors (quality: {inspection_quality:.1%})...")
            t0 = time.time()
            inspection_report_text = self.ai_helper.fix_ocr_errors(inspection_report_text)
            timing['fix_inspection_ocr'] = time.time() - t0
        else:
            timing['fix_inspection_ocr'] = 0
            if inspection_quality >= 0.95:
                logger.info(f"  ✅ Inspection quality excellent ({inspection_quality:.1%}), skipping OCR fix")
            elif inspection_quality < 0.50:
                logger.info(f"  ⚠️  Inspection quality very low ({inspection_quality:.1%}), likely not OCR errors, skipping")
        
        # Step 1: Parse documents into structured data
        logger.info("Parsing seller disclosure...")
        t0 = time.time()
        disclosure_doc = self.parser.parse_seller_disclosure(
            seller_disclosure_text, 
            property_address
        )
        timing['parse_disclosure'] = time.time() - t0
        
        logger.info("Parsing inspection report...")
        _progress('reading_report', 'Reading the inspection report...', 20)
        t0 = time.time()
        inspection_doc = self.parser.parse_inspection_report(
            inspection_report_text,
            property_address or disclosure_doc.property_address
        )
        timing['parse_inspection'] = time.time() - t0
        
        # 🧠 ML HYBRID ROUTING: Use trained model for high-confidence category overrides.
        #
        # v5.86.100: Two big changes here based on honest accuracy assessment:
        #
        #   1. Per-dimension thresholds. The classifier returns separate
        #      category_confidence and severity_confidence. Previous code
        #      gated on min(cat, sev) ≥ 0.85, which conflated the two.
        #
        #   2. Severity override is DISABLED. Current model: 65% severity
        #      accuracy, even at high confidence. Net-negative for customers
        #      because Claude does ~85%+ on severity. Until severity model
        #      meaningfully outperforms Claude, severity stays with Claude.
        #
        #      Category override stays enabled — model is 83% accurate at
        #      0.85+ confidence, comparable to Claude, and category mistakes
        #      have lower customer blast radius (related categories still
        #      surface real findings).
        #
        # When the severity model crosses ~80% accuracy at 0.90+ confidence
        # in a future retrain, flip CATEGORY_OVERRIDE_ENABLED -> True.
        CATEGORY_OVERRIDE_ENABLED = True
        SEVERITY_OVERRIDE_ENABLED = False  # see comment above
        CATEGORY_THRESHOLD = 0.85
        SEVERITY_THRESHOLD = 0.95  # would-be threshold if re-enabled

        ml_routed_cat = 0
        ml_routed_sev = 0
        ml_total = 0
        if inspection_doc.inspection_findings:
            try:
                from ml_inference import get_classifier
                clf = get_classifier()
                if clf.is_ready():
                    t0 = time.time()
                    texts = [f.description for f in inspection_doc.inspection_findings if f.description]
                    if texts:
                        results = clf.classify_batch(texts)
                        ml_total = len(results)
                        text_idx = 0
                        for finding in inspection_doc.inspection_findings:
                            if not finding.description:
                                continue
                            r = results[text_idx]
                            text_idx += 1
                            if not r.get('used_ml'):
                                continue

                            from document_parser import IssueCategory, Severity
                            cat_map = {v.value: v for v in IssueCategory}
                            sev_map = {v.value: v for v in Severity}

                            # Category override (enabled, threshold 0.85)
                            if CATEGORY_OVERRIDE_ENABLED:
                                cat_conf = r.get('category_confidence', 0)
                                if cat_conf >= CATEGORY_THRESHOLD:
                                    ml_cat = cat_map.get(r.get('category'))
                                    # v5.89.339: 'general' is the classifier's catch-all;
                                    # it carries no information, so it never overrides a
                                    # specific category Claude assigned. (With GENERAL in
                                    # the enum since .338, this override silently moved
                                    # every Edgemont finding into one "Other Items" bucket.)
                                    if ml_cat is IssueCategory.GENERAL:
                                        ml_cat = None
                                    if ml_cat:
                                        finding.category = ml_cat
                                        ml_routed_cat += 1

                            # Severity override (disabled — see comment above)
                            if SEVERITY_OVERRIDE_ENABLED:
                                sev_conf = r.get('severity_confidence', 0)
                                if sev_conf >= SEVERITY_THRESHOLD:
                                    ml_sev = sev_map.get(r.get('severity'))
                                    if ml_sev:
                                        finding.severity = ml_sev
                                        ml_routed_sev += 1
                    timing['ml_classify'] = time.time() - t0
                    if ml_routed_cat > 0 or ml_routed_sev > 0:
                        logger.info(f"🧠 ML hybrid: {ml_routed_cat}/{ml_total} category overrides, {ml_routed_sev}/{ml_total} severity overrides")
            except Exception as ml_err:
                logger.debug(f"ML inference skipped: {ml_err}")

        # 💰 ML COST PREDICTION (v5.86.100, gated v5.87.0)
        #
        # Wire the trained Cost Predictor into the analysis flow with a
        # confidence gate at 0.85, matching the architectural principle
        # that ML overrides baseline only when ML is confident.
        #
        # v5.87.0: cost confidence now comes from a real quantile regression
        # interval (p90 - p10)/p50 → exp decay → confidence ∈ [0,1].
        # Legacy point-estimate models get confidence=0.70 (neutral) so they
        # never meet the 0.85 bar; they effectively defer to baseline until
        # retrained with quantile objective.
        #
        # Order of precedence for finding cost:
        #   1. cost_from_document=True      → respect (document says exact $X)
        #   2. ML confidence ≥ 0.85         → use ML prediction
        #   3. ML confidence < 0.85 or err  → leave None, baseline handles it
        COST_CONFIDENCE_THRESHOLD = 0.85

        ml_cost_predicted = 0
        ml_cost_low_conf = 0
        ml_cost_skipped_doc = 0
        if inspection_doc.inspection_findings:
            try:
                from ml_inference import get_cost_predictor
                cp = get_cost_predictor()
                # v5.89.225: capture per-finding pricing provenance (ml vs
                # baseline) so we can measure the fallback rate by category.
                _prov = []
                def _catsev(_f):
                    _c = _f.category.value if hasattr(_f.category, 'value') else str(_f.category or '')
                    _s = _f.severity.value if hasattr(_f.severity, 'value') else str(_f.severity or '')
                    return (_c or None), (_s or None)
                if cp.is_ready():
                    t0 = time.time()
                    # Extract zip from address (5-digit pattern). Address is
                    # typically "1234 Main St, City, ST 90210".
                    import re as _re
                    from address_utils import extract_zip as _xz
                    zip_code = _xz(property_address)  # v5.89.339: never the house number

                    for finding in inspection_doc.inspection_findings:
                        if not finding.description:
                            continue
                        # Respect document-extracted costs — they're a stated fact
                        if getattr(finding, 'cost_from_document', False):
                            ml_cost_skipped_doc += 1
                            _pc, _ps = _catsev(finding)
                            _prov.append({'category': _pc, 'severity': _ps, 'source': 'doc',
                                          'confidence': None, 'threshold': COST_CONFIDENCE_THRESHOLD})
                            continue
                        # Skip if cost was already filled in elsewhere
                        if finding.estimated_cost_low and finding.estimated_cost_high:
                            _pc, _ps = _catsev(finding)
                            _prov.append({'category': _pc, 'severity': _ps, 'source': 'preset',
                                          'confidence': None, 'threshold': COST_CONFIDENCE_THRESHOLD})
                            continue

                        cat_str = finding.category.value if hasattr(finding.category, 'value') else str(finding.category or '')
                        sev_str = finding.severity.value if hasattr(finding.severity, 'value') else str(finding.severity or '')

                        result = cp.predict(
                            finding_text=finding.description,
                            category=cat_str,
                            severity=sev_str,
                            zip_code=zip_code,
                            property_price=property_price,
                        )
                        if not result.get('used_ml'):
                            _prov.append({'category': (cat_str or None), 'severity': (sev_str or None),
                                          'source': 'baseline_noml', 'confidence': None,
                                          'threshold': COST_CONFIDENCE_THRESHOLD})
                            continue

                        ml_conf = result.get('confidence', 0.0)
                        if ml_conf >= COST_CONFIDENCE_THRESHOLD:
                            finding.estimated_cost_low = result.get('cost_low')
                            finding.estimated_cost_high = result.get('cost_high')
                            ml_cost_predicted += 1
                            _prov.append({'category': (cat_str or None), 'severity': (sev_str or None),
                                          'source': 'ml', 'confidence': ml_conf,
                                          'threshold': COST_CONFIDENCE_THRESHOLD})
                        else:
                            # Below threshold — defer to downstream baseline
                            ml_cost_low_conf += 1
                            _prov.append({'category': (cat_str or None), 'severity': (sev_str or None),
                                          'source': 'baseline_lowconf', 'confidence': ml_conf,
                                          'threshold': COST_CONFIDENCE_THRESHOLD})

                    timing['ml_cost_predict'] = time.time() - t0
                    if ml_cost_predicted > 0 or ml_cost_low_conf > 0:
                        logger.info(f"💰 ML Cost Predictor: {ml_cost_predicted} priced (conf ≥ 0.85), "
                                    f"{ml_cost_low_conf} deferred to baseline (low conf), "
                                    f"{ml_cost_skipped_doc} skipped (doc-stated)")
                else:
                    # v5.89.225: predictor not ready -> every finding falls to
                    # baseline. Record that honestly so the rate is not blank.
                    for finding in inspection_doc.inspection_findings:
                        if not getattr(finding, "description", None):
                            continue
                        if getattr(finding, "cost_from_document", False):
                            continue
                        _pc, _ps = _catsev(finding)
                        _prov.append({"category": _pc, "severity": _ps,
                                      "source": "baseline_noml", "confidence": None,
                                      "threshold": COST_CONFIDENCE_THRESHOLD})
                # v5.89.225: persist provenance (forward-looking; never fatal)
                if _prov:
                    try:
                        from cost_provenance import record_pricing_provenance
                        record_pricing_provenance(_prov)
                    except Exception:
                        pass
            except Exception as cp_err:
                logger.debug(f"ML cost prediction skipped: {cp_err}")
        
        # v5.89.355: per-finding "verification" removed. The provenance gate in
        # document_parser already marks every kept finding verified=True because
        # its text was found in the document, a stronger check than the single
        # Sonnet call this block made on the most expensive finding (which also
        # passed on any exception). The block then overwrote every OTHER finding
        # with verified=False / "Not verified (cost optimization)", so 'verified'
        # meant three different things. One fewer model call per analysis.
        for _f in (inspection_doc.inspection_findings or []):
            if getattr(_f, 'verified', False):
                _f.confidence = 1.0
                _f.confidence_explanation = "Quoted from the inspection report"
                if not getattr(_f, 'evidence', None):
                    _f.evidence = [getattr(_f, 'raw_text', '') or getattr(_f, 'description', '')]
        timing['confidence_scoring'] = 0

        # Step 2: Cross-reference disclosures vs inspection.
        # v5.89.370: runs in a background thread. It is one output-bound Sonnet
        # call (up to 8,000 tokens), and the public-records check below (another
        # Sonnet call) needs only the research and the raw texts, not its
        # result -- so the two model calls now overlap instead of queueing.
        logger.info("Cross-referencing documents...")
        _progress('crossref', 'Comparing disclosure and inspection, checking public records...', 50)
        t0 = time.time()
        from concurrent.futures import ThreadPoolExecutor as _XrefPool
        _xref_app = None
        try:
            from flask import current_app as _ca, has_app_context as _hac
            if _hac():
                _xref_app = _ca._get_current_object()
        except Exception:
            pass

        def _run_cross_reference():
            if _xref_app is None:
                return self.cross_ref_engine.cross_reference(disclosure_doc, inspection_doc)
            with _xref_app.app_context():   # keeps per-call telemetry recording
                return self.cross_ref_engine.cross_reference(disclosure_doc, inspection_doc)

        _xref_pool = _XrefPool(max_workers=1, thread_name_prefix='cross_ref')
        _xref_future = _xref_pool.submit(_run_cross_reference)
        _xref_pool.shutdown(wait=False)

        # Research is first needed below (public-records check, shadow run,
        # market intel). Resolve it now: it has been running in parallel.
        if research_resolver is not None:
            _rw0 = time.time()
            try:
                _resolved = research_resolver()
                if _resolved is not None:
                    research_data = _resolved
            except Exception as _rr_e:
                logger.warning(f"research resolver failed (continuing without): {_rr_e}")
            timing['research_wait'] = time.time() - _rw0

        # 🤖 Step 2b: External Verification — AI cross-references documents against public records
        # PATENT-WORTHY: Claude reasons about what the seller said vs what government data shows
        external_verifications = []
        research_profile = research_data.get('profile', {}) if research_data else {}
        
        if research_profile and self.ai_helper.enabled:
            logger.info("🤖 AI cross-referencing seller claims against government records...")
            _ev0 = time.time()
            
            external_verifications = self.ai_helper.cross_reference_against_public_records(
                research_profile=research_profile,
                seller_disclosure_text=seller_disclosure_text,
                inspection_report_text=inspection_report_text,
                property_price=property_price
            )
            
            if external_verifications:
                logger.info(f"   🔍 AI found {len(external_verifications)} external verification findings")
                for ev in external_verifications:
                    icon = '🔴' if ev['severity'] == 'high' else '🟡' if ev['severity'] == 'medium' else 'ℹ️'
                    logger.info(f"      {icon} [{ev['type']}] {ev['title'][:70]}")
            else:
                logger.info("   ✅ AI found no contradictions between seller claims and public records")
            
            timing['external_verification'] = time.time() - _ev0
        elif research_profile:
            logger.info("🤖 AI unavailable — skipping external verification")
            timing['external_verification'] = 0
        
        # Join the cross-reference (raises here exactly as the inline call did).
        cross_ref = _xref_future.result()
        timing['cross_reference'] = time.time() - t0

        # Shadow-run the reasoning/ engine (flag OFFERWISE_REASONING_SHADOW, off by
        # default). Measures reasoning vs the live engine on real traffic — Layer A
        # at scale. Fully swallowed: it can NEVER affect the live result. (v5.89.233)
        import os as _os
        if _os.environ.get('OFFERWISE_REASONING_SHADOW', '').lower() in ('1', 'true', 'yes', 'on'):
            try:
                from reasoning_shadow import run_reasoning_shadow
                from jurisdiction_resolver import resolve_property_type
                _shadow_ptype = resolve_property_type(
                    ((research_data or {}).get('profile') or {}).get('property_type'))
                run_reasoning_shadow(
                    inspection_text=inspection_report_text,
                    disclosure_text=seller_disclosure_text,
                    property_address=property_address,
                    property_price=property_price,
                    live_cross_ref=cross_ref,
                    analysis_id=getattr(self, '_current_analysis_id', None),
                    property_type=_shadow_ptype,
                )
            except Exception as _shadow_e:
                logger.warning(f"[SHADOW] wire failed (non-fatal): {_shadow_e}")
        
        # Step 3: Calculate risk scores
        _progress('risk', 'Scoring risks and repair costs...', 75)
        logger.info("Calculating risk scores...")
        t0 = time.time()
        from address_utils import extract_zip as _xz_risk
        risk_score = self.risk_model.calculate_risk_score(
            findings=inspection_doc.inspection_findings,
            cross_ref_report=cross_ref,
            property_price=property_price,
            buyer_profile=buyer_profile,
            zip_code=_xz_risk(property_address),  # v5.89.339: same metro-adjusted costs as the itemized breakdown
        )
        risk_score.property_address = disclosure_doc.property_address or inspection_doc.property_address
        timing['risk_scoring'] = time.time() - t0
        
        # Step 4: Generate buyer-specific strategies
        logger.info("Generating strategies...")
        t0 = time.time()
        
        # Phase 2: Build market intelligence from research agent data (zero extra API calls)
        market_intel = None
        if property_address and len(property_address) >= 15:
            try:
                from market_intelligence import MarketIntelligenceEngine
                mi_engine = MarketIntelligenceEngine()
                
                if research_data and research_data.get('tool_results'):
                    # Preferred: consume data already fetched by research agent
                    market_intel = mi_engine.from_research_data(
                        research_data=research_data,
                        asking_price=int(property_price),
                        address=property_address,
                    )
                else:
                    # Fallback: call RentCast directly (research agent didn't run or timed out)
                    try:
                        import os as _os2, requests as _req2, re as _re2
                        _rc_key = _os2.environ.get('RENTCAST_API_KEY', '')
                        if _rc_key and property_address:
                            from rentcast_cache import rentcast_get as _rc_get2  # v5.89.356
                            _avm2 = _rc_get2('avm/value',
                                params={'address': property_address, 'compCount': 10, 'maxRadius': 5, 'daysOld': 180},
                                timeout=8, api_key=_rc_key)
                            if _avm2.status_code == 200:
                                _avmd = _avm2.json()
                                _comps2 = []
                                for _c2 in (_avmd.get('comparables') or []):
                                    _p2 = int(_c2.get('price', 0) or 0)
                                    if not _p2: continue
                                    _sq2 = int(_c2.get('squareFootage', 0) or 0)
                                    _comps2.append({'price': _p2, 'sqft': _sq2,
                                        'price_per_sqft': round(_p2/_sq2,2) if _sq2 else 0,
                                        'bedrooms': int(_c2.get('bedrooms',0) or 0),
                                        'days_on_market': int(_c2.get('daysOnMarket',0) or 0),
                                        'status': _c2.get('status',''), 'distance_miles': float(_c2.get('distance',0) or 0)})
                                _ms2 = {}
                                from address_utils import extract_zip as _xz2
                                _zm2 = _re2.match(r'(\d{5})', _xz2(property_address))
                                if _zm2:
                                    try:
                                        _msr2 = _rc_get2('markets', params={'zipCode': _zm2.group(1), 'historyRange': 1},
                                                         timeout=6, api_key=_rc_key)
                                        if _msr2.status_code == 200:
                                            _sd2 = _msr2.json().get('saleData', _msr2.json())
                                            _ms2 = {'zip_code': _zm2.group(1),
                                                'average_days_on_market': int(_sd2.get('averageDaysOnMarket',0) or 0),
                                                'total_listings': int(_sd2.get('totalListings',0) or 0),
                                                'median_price_per_sqft': float(_sd2.get('medianPricePerSquareFoot',0) or 0)}
                                    except Exception: pass
                                _fallback_rd = {'tool_results': [
                                    {'tool_name':'rentcast','status':'success','data':{
                                        'found':True,
                                        'avm_price': int(_avmd.get('price',0) or 0),
                                        'avm_price_low': int(_avmd.get('priceRangeLow',0) or 0),
                                        'avm_price_high': int(_avmd.get('priceRangeHigh',0) or 0),
                                        'comparables': _comps2}},
                                    {'tool_name':'market_stats','status':'success' if _ms2 else 'skipped','data':_ms2}
                                ]}
                                market_intel = mi_engine.from_research_data(_fallback_rd, int(property_price), property_address)
                                logger.warning(f"[MARKET] 🔄 Fallback direct fetch: AVM={getattr(market_intel,'avm_price',0)} quality={getattr(market_intel,'data_quality','?')}")
                    except Exception as _fe:
                        logger.warning(f"[MARKET] Fallback direct fetch failed: {_fe}")
                logger.info(f"📊 Market intelligence: quality={market_intel.data_quality}, "
                             f"temp={market_intel.market_temperature}")
            except Exception as e:
                logger.warning(f"📊 Market intelligence failed (non-fatal): {e}")
                market_intel = None
        
        # Predict hidden issues BEFORE the offer strategy, so the "hidden-issue
        # reserve" line in the offer math can be the itemized SUM of these
        # predictions rather than a flat percentage of asking. (v5.89.247: a
        # 10%-of-asking haircut was being labeled "Hidden-issue reserve" — e.g.
        # $90k on a $900k listing — while the reserve section itemized only a
        # fraction of it. The reserve a buyer takes into a negotiation must equal
        # what the report can defend.) Computed once here; reused for the return.
        import time as _time_pi
        _t_pi = _time_pi.time()
        predicted_issues = None
        try:
            predicted_issues = self.predictive_engine.predict_hidden_issues(
                current_findings=inspection_doc.inspection_findings,
                property_metadata={'age': 0, 'type': 'single_family', 'location': property_address}
            )
        except Exception as e:
            logger.info(f"   ⚠️  Predictive engine (pre-offer) failed: {e}")

        offer_strategy = self._generate_offer_strategy(
            property_price, risk_score, cross_ref, buyer_profile, buyer_concerns,
            market_intel=market_intel, predicted_issues=predicted_issues
        )
        
        inspection_priorities = self._generate_inspection_priorities(
            inspection_doc, risk_score, buyer_profile
        )
        
        negotiation_strategy = self._generate_negotiation_strategy(
            property_price, risk_score, cross_ref, buyer_profile, offer_strategy
        )
        
        decision_framework = self._generate_decision_framework(
            property_price, risk_score, cross_ref, buyer_profile, offer_strategy
        )
        timing['strategy_generation'] = time.time() - t0
        _progress('offer', 'Building your offer strategy...', 85)
        
        # Step 5: Generate strategic options (property-specific buyer actions)
        logger.info("Generating strategic options...")
        t0 = time.time()
        offer_score = 100 - risk_score.overall_risk_score  # Convert risk to offer score
        strategic_options_objs = self.options_generator.generate_options(
            offer_score=offer_score,
            findings_count=sum(
                1 for f in inspection_doc.inspection_findings
                if getattr(f, 'severity', None) and str(getattr(f.severity, 'value', f.severity)).lower()
                in ('critical', 'major', 'moderate')
            ),
            transparency_score=cross_ref.transparency_score,
            total_repair_costs=risk_score.total_repair_cost_high,
            property_price=property_price,
            buyer_profile={
                'biggest_regret': buyer_profile.biggest_regret,
                'max_budget': buyer_profile.max_budget
            },
            market_context=offer_strategy.get('market_context'),
            recommended_offer=offer_strategy.get('recommended_offer'),
            walk_away_price=offer_strategy.get('walk_away_price'),
        )
        
        # Convert strategic options to dicts for JSON serialization
        strategic_options = [
            {
                'title': opt.title,
                'icon': opt.icon,
                'strategy': opt.strategy,
                'tactics': opt.tactics,
                'rationale': opt.rationale,
                'risk_level': opt.risk_level,
                'probability_success': opt.probability_success,
                'next_steps': opt.next_steps
            }
            for opt in strategic_options_objs
        ]
        timing['strategic_options'] = time.time() - t0
        
        # 🚀 BILLION-DOLLAR INNOVATIONS
        logger.info("=" * 60)
        logger.info("🚀 GENERATING PATENTABLE INNOVATIONS")
        logger.info("=" * 60)
        
        # Innovation #1: Generate Property Risk DNA™
        logger.info("🧬 Encoding Property Risk DNA...")
        t0 = time.time()
        risk_dna = None
        market_benchmarks = None
        try:
            # Ensure all values are not None
            total_repair_high = risk_score.total_repair_cost_high if risk_score.total_repair_cost_high is not None else 0
            total_repair_low = risk_score.total_repair_cost_low if risk_score.total_repair_cost_low is not None else 0
            overall_risk = risk_score.overall_risk_score if risk_score.overall_risk_score is not None else 0
            
            risk_dna = self.dna_encoder.encode_property(
                property_analysis={
                    'total_repair_cost_high': total_repair_high,
                    'total_repair_cost_low': total_repair_low,
                    'overall_risk_score': overall_risk,
                    'asking_price': property_price,
                    'recommended_price_reduction': 0  # Add this to avoid None
                },
                inspection_findings=inspection_doc.inspection_findings,
                cross_reference_report=cross_ref,
                property_metadata={
                    'id': property_address,
                    'address': property_address,
                    'price': property_price,
                    'age': 0,  # Would come from metadata
                    'buyer_max_budget': buyer_profile.max_budget if buyer_profile.max_budget else property_price
                }
            )
            logger.info(f"   ✅ Risk DNA: {risk_dna.composite_score:.1f}/100 ({risk_dna.risk_category})")
            
            # VALIDATION: Check alignment between overall_risk_score and risk_dna.composite_score
            # Note: Risk DNA now applies automatic correction for large gaps (>15 points)
            score_gap = abs(overall_risk - risk_dna.composite_score)
            if score_gap > 20:
                # Even with correction, gap is large - may indicate calculation issue
                logger.warning(f"⚠️  LARGE SCORE GAP DETECTED (post-correction)!")
                logger.warning(f"   overall_risk_score: {overall_risk:.1f}/100")
                logger.warning(f"   risk_dna.composite_score: {risk_dna.composite_score:.1f}/100")
                logger.warning(f"   Gap: {score_gap:.1f} points (threshold: 20)")
                logger.warning(f"   This gap persists despite automatic correction")
                logger.info(f"   ⚠️  WARNING: Large score gap of {score_gap:.1f} points detected")
                logger.info(f"      overall_risk: {overall_risk:.1f}, risk_dna: {risk_dna.composite_score:.1f}")
            elif score_gap > 10:
                # Moderate gap - acceptable but log it
                logger.info(f"   ℹ️  Score gap: {score_gap:.1f} points (acceptable range)")
            else:
                # Good alignment
                logger.info(f"   ✅ Excellent score alignment (gap: {score_gap:.1f} points)")
            
            # Get market benchmarks (if enough data)
            if len(self.dna_encoder.dna_database) >= 2:
                market_benchmarks = self.dna_encoder.get_market_benchmarks(risk_dna)
                logger.info(f"   📊 Benchmarked against {market_benchmarks.get('similar_count', 0)} similar properties")
        except Exception as e:
            import traceback
            error_details = traceback.format_exc()
            logger.info(f"   ⚠️  Risk DNA generation failed: {e}")
            logger.info(f"   📋 Full error details:\n{error_details}")
            logger.error(f"Risk DNA error: {e}\n{error_details}")
        timing['risk_dna'] = time.time() - t0
        
        # Innovation #2: Generate Transparency Report™
        logger.info("🔍 Scoring Seller Transparency...")
        t0 = time.time()
        transparency_report = None
        _transparency_applicable = getattr(cross_ref, 'transparency_applicable', True)
        try:
            # Build property metadata from research data for transparency verification
            property_metadata = None
            if research_profile:
                property_metadata = {
                    'research_profile': research_profile,
                    'external_verifications': external_verifications,
                    'flood_zone': research_profile.get('flood_zone'),
                    'earthquake_zone': research_profile.get('earthquake_zone'),
                    'fire_hazard_zone': research_profile.get('fire_hazard_zone'),
                    'disaster_count': len(research_profile.get('disaster_declarations', [])),
                    'zip_median_home_value': research_profile.get('zip_median_home_value'),
                }

            if not _transparency_applicable:
                # v5.89.121: No seller disclosure was provided. We have no basis
                # to judge transparency, so we do NOT produce a transparency report
                # (a fabricated grade here would be misleading). Downstream UI hides
                # the Transparency Report and disclosure-gap sections in this case.
                logger.info("   ℹ️  Transparency not applicable (no disclosure provided) — skipping transparency report")
            else:
                transparency_report = self.transparency_scorer.score_transparency(
                    disclosure_doc=disclosure_doc,
                    inspection_doc=inspection_doc,
                    cross_reference_report=cross_ref,
                    property_metadata=property_metadata
                )
                logger.info(f"   ✅ Transparency: {transparency_report.transparency_score}/100 (Grade {transparency_report.grade.value})")
                logger.info(f"   🚨 Red flags: {len(transparency_report.red_flags)}")
                logger.info(f"   ⚠️  Undisclosed issues: {len(transparency_report.undisclosed_issues)}")
        except Exception as e:
            logger.info(f"   ⚠️  Transparency scoring failed: {e}")
            logger.error(f"Transparency error: {e}")
        timing['transparency_report'] = time.time() - t0
        
        # Innovation #3: Predict Hidden Issues™
        logger.info("🔮 Predicting Hidden Issues...")
        t0 = time.time()
        # predicted_issues already computed before the offer strategy (so the
        # reserve is the itemized sum of these). Here we only log, time, and train.
        try:
            if predicted_issues:
                logger.info(f"   ✅ Predictions: {len(predicted_issues)} hidden/future issues detected")
                for i, pred in enumerate(predicted_issues[:3], 1):
                    logger.info(f"      {i}. {pred.predicted_issue} ({pred.probability:.0%} probability)")
        except Exception as e:
            logger.info(f"   ⚠️  Prediction logging skipped: {e}")
        timing['predicted_issues'] = _time_pi.time() - _t_pi
        
        # Train predictive engine on this analysis (for future learning)
        t0 = time.time()
        try:
            self.predictive_engine.train_on_analysis({
                'inspection_findings': inspection_doc.inspection_findings,
                'cross_reference_report': cross_ref,
                'property_metadata': {'age': 0},
                'total_repair_costs': risk_score.total_repair_cost_high
            })
        except Exception as e:
            logger.error(f"Training error: {e}")
        timing['training'] = time.time() - t0
        
        # ═══ AI INTELLIGENCE LAYER ═══════════════════════════════════════════════
        # Runs LLM intelligence on top of rule-based analysis.
        # Does NOT replace anything — enhances, verifies, and catches missed items.
        # v5.89.355: the hybrid_ai layer (three more Sonnet calls: a second
        # parse of the first and last 6k characters, a contradiction pass, a
        # cost pass) was removed. Its output had no consumer in the report, its
        # cost pass always received rule_cost_breakdown=None, and its un-gated
        # merged findings were stored in result_json. hybrid_ai stays None.
        hybrid_result = None
        timing['ai_layer'] = 0.0

        logger.info("=" * 60)
        logger.info("✅ ALL INNOVATIONS GENERATED SUCCESSFULLY")
        logger.info("=" * 60)
        
        # Calculate total time
        timing['total'] = time.time() - start_time
        
        # ⏱️  PERFORMANCE REPORT
        logger.info("\n" + "=" * 80)
        logger.info("⏱️  INTELLIGENCE PERFORMANCE BREAKDOWN")
        logger.info("=" * 80)
        for key, duration in sorted(timing.items(), key=lambda x: -x[1]):
            if key != 'total':
                pct = (duration / timing['total'] * 100) if timing['total'] > 0 else 0
                logger.info(f"{key:.<50} {duration:>6.2f}s ({pct:>5.1f}%)")
        logger.info("-" * 80)
        logger.info(f"{'TOTAL':.<50} {timing['total']:>6.2f}s (100.0%)")
        logger.info("=" * 80)
        
        # Highlight slowest operations
        slow_ops = [(k, v) for k, v in timing.items() if v > 5.0 and k != 'total']
        if slow_ops:
            logger.info("\n⚠️  SLOW OPERATIONS (>5s):")
            for key, duration in sorted(slow_ops, key=lambda x: -x[1]):
                logger.info(f"   • {key}: {duration:.2f}s")
        logger.info("")
        
        return PropertyAnalysis(
            property_address=risk_score.property_address,
            analysis_date=datetime.utcnow().strftime("%Y-%m-%d"),  # 🛡️ FIX Bug #14: Dynamic date
            seller_disclosure=disclosure_doc,
            inspection_report=inspection_doc,
            cross_reference=cross_ref,
            risk_score=risk_score,
            offer_strategy=offer_strategy,
            inspection_priorities=inspection_priorities,
            negotiation_strategy=negotiation_strategy,
            decision_framework=decision_framework,
            strategic_options=strategic_options,
            # 🚀 BILLION-DOLLAR INNOVATIONS
            risk_dna=risk_dna,
            transparency_report=transparency_report,
            predicted_issues=predicted_issues,
            market_benchmarks=market_benchmarks,
            buyer_concerns=buyer_concerns,  # 🎯 Enhanced concern detection
            external_verifications=external_verifications if external_verifications else None,
            market_intelligence=market_intel.to_dict() if market_intel and hasattr(market_intel, 'to_dict') else None,
            hybrid_ai=hybrid_result,
        )
    
    def _generate_offer_strategy(
        self,
        property_price: float,
        risk_score: PropertyRiskScore,
        cross_ref: CrossReferenceReport,
        buyer_profile: BuyerProfile,
        buyer_concerns: BuyerConcerns,
        market_intel=None,
        predicted_issues=None
    ) -> Dict[str, Any]:
        """Generate specific offer recommendations — now market-aware (Phase 2)"""
        
        import logging
        logging.info(f"💰 Generating offer strategy: price=${property_price}")
        
        # Calculate recommended offer price
        base_discount = 0.0
        
        # Discount based on repair costs - DEFENSIVE: Handle None values
        cost_low = risk_score.total_repair_cost_low if risk_score.total_repair_cost_low is not None else 0.0
        cost_high = risk_score.total_repair_cost_high if risk_score.total_repair_cost_high is not None else 0.0
        
        repair_cost_avg = (cost_low + cost_high) / 2
        # Use 100% of repair costs as starting point for negotiation
        cost_discount = repair_cost_avg
        
        # ── Hidden-issue reserve (v5.89.247) ──────────────────────────────────
        # The reserve MUST equal the itemized predicted-hidden-issue list the
        # report shows the buyer — never a flat percentage of asking. Previously
        # this was property_price * {0.10, 0.05, 0.02} by risk tier, which put an
        # unbacked number (e.g. $90k on a $900k listing) on a line labeled
        # "Hidden-issue reserve" while the itemized section totaled a fraction of
        # it. That is the tight-but-fabricated failure mode. Now the reserve is
        # the sum of the SAME predictions the reserve section itemizes, so the
        # offer math and the section reconcile by construction. No predictions ->
        # no reserve (honest: we don't reserve for issues we can't name).
        risk_discount = _reserve_from_predicted_issues(predicted_issues)
        
        # Disclosure-risk is LEVERAGE, not a price discount (v5.89.249). A seller
        # under-disclosing something the inspection found does not make the house
        # worth less — the repair cost of that finding is ALREADY in cost_discount
        # (repairs). Charging a separate flat 3% of asking on top double-counted
        # the same gap and padded the offer with a number no line item defends.
        # The gaps now surface where they belong — as negotiating leverage in the
        # "What the Seller Didn't Tell You" section, backed by the repair credits
        # already itemized. No separate disclosure dollar reduces the offer.
        transparency_discount = 0.0

        total_discount = cost_discount + risk_discount + transparency_discount
        recommended_offer = property_price - total_discount
        
        # ── Phase 2: Market Intelligence Adjustment ───────────────────────
        market_adjustment = 0.0
        market_context = {}
        
        logger.warning(f"[MARKET] 📊 Market intel: {'yes' if market_intel else 'None'} quality={getattr(market_intel,'data_quality','n/a')} avm={getattr(market_intel,'avm_price',0)} temp={getattr(market_intel,'market_temperature','n/a')}")
        if market_intel and hasattr(market_intel, 'data_quality') and market_intel.data_quality != "none":
            from market_intelligence import apply_market_adjustment
            market_result = apply_market_adjustment(recommended_offer, property_price, market_intel)
            logger.warning(f"[MARKET] 📊 Market adj: applied={market_result.get('market_applied')} temp={market_result.get('market_temperature')} avm={market_result.get('estimated_value',0)}")
            
            if market_result.get('market_applied'):
                market_adjustment = market_result.get('market_adjustment_amount', 0)
                recommended_offer = market_result.get('adjusted_offer', recommended_offer)
                market_context = {
                    'market_applied': True,
                    'market_temperature': market_result.get('market_temperature', ''),
                    'buyer_leverage': market_result.get('buyer_leverage', ''),
                    'estimated_value': market_result.get('estimated_value', 0),
                    'comp_median_price': market_result.get('comp_median_price', 0),
                    'comp_count': market_result.get('comp_count', 0),
                    'asking_vs_avm_pct': market_result.get('asking_vs_avm_pct', 0),
                    'market_adjustment_amount': market_adjustment,
                    'market_adjustment_pct': market_result.get('market_adjustment_pct', 0),
                    'market_discount_basis': market_result.get('market_discount_basis', ''),
                    'market_rationale': market_result.get('rationale', ''),
                    # AVM confidence range
                    'avm_range_low': getattr(market_intel, 'value_range_low', 0),
                    'avm_range_high': getattr(market_intel, 'value_range_high', 0),
                    'avm_confidence_range_pct': getattr(market_intel, 'avm_confidence_range_pct', 0),
                    # Comps detail
                    # v5.89.312: the comp ROWS, not just the aggregates. Without this,
                    # market_context carried comp_count/median/avg but nothing
                    # identifying, so a full report could never show which sales the
                    # valuation rested on. Capped at 25 to bound result_json size.
                    'comparables': (getattr(market_intel, 'comps', None) or [])[:25],
                    'asking_vs_comps_pct': getattr(market_intel, 'asking_vs_comps_pct', 0),
                    'comp_avg_price_per_sqft': getattr(market_intel, 'comp_avg_price_per_sqft', 0),
                    'comp_avg_dom': getattr(market_intel, 'comp_avg_dom', 0),
                    # Distressed sales
                    'foreclosure_count': getattr(market_intel, 'foreclosure_count', 0),
                    'short_sale_count': getattr(market_intel, 'short_sale_count', 0),
                    'new_construction_count': getattr(market_intel, 'new_construction_count', 0),
                    'distressed_pct': getattr(market_intel, 'distressed_pct', 0),
                    # Price positioning
                    'price_percentile': getattr(market_intel, 'price_percentile', 0),
                    'price_vs_type_median_pct': getattr(market_intel, 'price_vs_type_median_pct', 0),
                    'price_vs_bed_median_pct': getattr(market_intel, 'price_vs_bed_median_pct', 0),
                    # Market stats
                    'zip_code': getattr(market_intel.market, 'zip_code', '') if hasattr(market_intel, 'market') else '',
                    'median_price_per_sqft': getattr(market_intel.market, 'median_price_per_sqft', 0) if hasattr(market_intel, 'market') else 0,
                    'total_listings': getattr(market_intel.market, 'total_listings', 0) if hasattr(market_intel, 'market') else 0,
                    'new_listings': getattr(market_intel.market, 'new_listings_this_month', 0) if hasattr(market_intel, 'market') else 0,
                    'avg_dom': getattr(market_intel.market, 'average_days_on_market', 0) if hasattr(market_intel, 'market') else 0,
                    'price_trend_pct': getattr(market_intel.market, 'price_trend_pct', 0) if hasattr(market_intel, 'market') else 0,
                    'inventory_trend_pct': getattr(market_intel.market, 'inventory_trend_pct', 0) if hasattr(market_intel, 'market') else 0,
                    # Type + bedroom specific
                    'type_match_median': getattr(market_intel.market, 'type_match_median', 0) if hasattr(market_intel, 'market') else 0,
                    'bed_match_median': getattr(market_intel.market, 'bed_match_median', 0) if hasattr(market_intel, 'market') else 0,
                    # Monthly history for charts
                    'history': getattr(market_intel.market, 'history', []) if hasattr(market_intel, 'market') else [],
                }
                logging.info(f"📊 Market adjustment applied: ${market_adjustment:+,.0f} "
                             f"({market_result.get('market_adjustment_pct', 0):+.1%})")
        # ──────────────────────────────────────────────────────────────────
        
        # DEFENSIVE: Ensure recommended_offer is never None
        if recommended_offer is None or str(recommended_offer).lower() == 'nan':
            recommended_offer = property_price  # Default to asking price if calculation fails
        
        # Ensure recommended_offer is not negative
        recommended_offer = max(0, recommended_offer)
        
        # 🎯 ADJUST FOR BUYER CONCERNS - Enhanced with comprehensive detection
        logging.info("=" * 80)
        logging.info("🎯 ADJUSTING OFFER BASED ON BUYER CONCERNS")
        
        # Buyer psychology no longer bends the recommended offer (v5.89.250). The
        # recommended offer is what the PROPERTY and report justify — identical for
        # every buyer looking at the same house — so it can never read "justified
        # by the report" while secretly moving on the buyer's stated feelings.
        # (Previously: aggressive/time-pressure nudged it UP 30% of discount,
        # conservative DOWN 10%, a stated safety concern DOWN a flat 2% — which
        # also double-counted the safety findings already in repairs — and
        # budget+past-trauma DOWN 15%. On one $900k property that swung the
        # "recommended" number across a ~$50k range on emotion alone.)
        #
        # Buyer psychology now does its honest job on the POSTURE axis instead: the
        # aggressive / conservative offer variants (the spread around this anchor)
        # are where "how hard do you want to push" lives. These three terms remain
        # in the breakdown as zeros so the reconciliation invariant and any
        # consumers are unaffected; THE MATH simply never renders them.
        sentiment_adjustment = 0
        safety_adjustment = 0
        buffer_adjustment = 0

        # Detected concerns still steer NON-price behavior (which systems to
        # highlight, contingency posture) — just not the recommended dollar.
        if buyer_concerns.primary_concerns:
            logging.info(f"   📋 Buyer priorities: {', '.join(buyer_concerns.primary_concerns)}")
            logging.info(f"   🎯 These systems will be highlighted in the analysis report")

        logging.info("=" * 80)

        # Cap at buyer's max budget
        if buyer_profile.max_budget:
            recommended_offer = min(recommended_offer, buyer_profile.max_budget)
        
        # Final safety check
        if recommended_offer is None or str(recommended_offer).lower() == 'nan':
            recommended_offer = property_price
        
        # 🛡️ CRITICAL FLOOR: Ensure offer is never negative after ALL adjustments
        # Minimum offer is 10% of asking price (no property is worth $0)
        offer_floor = property_price * 0.10
        recommended_offer = max(offer_floor, recommended_offer)

        # ── Reconciliation invariant (v5.89.242) ──────────────────────────────
        # The offer a buyer takes into a negotiation MUST equal asking minus the
        # itemized, justified deductions — never an unexplained number. Recompute
        # it from the SAME components discount_breakdown itemizes, so the headline
        # can never drift from the math it shows. (This closes the failure where a
        # $200k offer on a $900k listing showed $67k of justified line items and a
        # note laundering the $633k gap as "rounding, caps".) Every term below is
        # also a line in discount_breakdown; on a healthy analysis this equals the
        # value already computed, so it is a no-op — it only bites when the number
        # has drifted from what the report can defend.
        _defensible_offer = (property_price
                             - cost_discount - risk_discount - transparency_discount
                             + market_adjustment + sentiment_adjustment
                             - safety_adjustment - buffer_adjustment)
        if buyer_profile.max_budget:
            _defensible_offer = min(_defensible_offer, buyer_profile.max_budget)
        _defensible_offer = min(property_price, _defensible_offer)  # never recommend above asking
        _defensible_offer = round(max(offer_floor, _defensible_offer))
        if abs(_defensible_offer - recommended_offer) > max(1000, property_price * 0.01):
            logger.error(
                f"[OFFER] recommended_offer ${recommended_offer:,.0f} drifted from the "
                f"breakdown-justified ${_defensible_offer:,.0f} on a ${property_price:,.0f} "
                f"listing — clamping to the defensible figure so the headline matches its "
                f"own itemized math (repairs/risk/transparency/market/sentiment/safety/buffer)."
            )
        recommended_offer = _defensible_offer

        # Round to whole dollar — no floating point decimals
        recommended_offer = round(recommended_offer)

        # ── Walk-away ceiling (v5.89.355) ────────────────────────────────────
        # The most you should pay and still have the LOW end of the documented
        # repairs plus the hidden-issue reserve covered. Built from the same
        # components as the offer, never from a percentage of asking (the risk
        # model used to subtract 10%, 5% or 3% of price on top of repairs). It
        # is never below the recommended offer and never above asking or the
        # buyer's maximum budget.
        walk_away_price = property_price - cost_low - risk_discount + market_adjustment
        walk_away_price = max(recommended_offer, walk_away_price)
        walk_away_price = min(property_price, walk_away_price)
        if buyer_profile.max_budget:
            walk_away_price = min(walk_away_price, buyer_profile.max_budget)
        walk_away_price = round(max(0, walk_away_price))
        
        logging.info("=" * 80)
        logging.info("📊 OFFER CALCULATION COMPLETE")
        logging.info(f"   property_price: ${property_price:,.0f}")
        logging.info(f"   total_discount: ${total_discount:,.0f}")
        logging.info(f"   recommended_offer FINAL: ${recommended_offer:,.0f}")
        logging.info("=" * 80)
        
        # Ensure discount calculations are also safe
        discount_from_ask = property_price - recommended_offer
        discount_percentage = (discount_from_ask / property_price * 100) if property_price > 0 else 0
        
        # 🛡️ CLAMP discount percentage to [0, 90] — no negative discounts or >90% discounts
        discount_percentage = max(0, min(90, discount_percentage))
        
        # 🔍 VALIDATION: Ensure math is correct
        expected_offer = property_price - discount_from_ask
        if abs(expected_offer - recommended_offer) > 1.0:  # Allow $1 rounding error
            logging.warning(f"⚠️ Offer calc mismatch: expected ${expected_offer:,.0f} vs actual ${recommended_offer:,.0f}")
        
        # 🔍 VALIDATION: Log if percentage was clamped
        raw_pct = (property_price - recommended_offer) / property_price * 100 if property_price > 0 else 0
        if raw_pct > 90 or raw_pct < 0:
            logging.warning(f"⚠️ Discount percentage clamped: raw {raw_pct:.1f}% → {discount_percentage:.1f}%")
        
        # Contingency strategy
        has_resale_impact = any(cat.affects_resale for cat in risk_score.category_scores)
        contingencies = {
            "inspection": "REQUIRED" if risk_score.risk_tier in ["HIGH", "CRITICAL"] else "RECOMMENDED",
            "financing": "STANDARD",
            "appraisal": "RECOMMENDED" if has_resale_impact else "OPTIONAL"
        }
        
        # Compute repair_cost_avg for frontend
        repair_low = risk_score.total_repair_cost_low if hasattr(risk_score, 'total_repair_cost_low') else 0
        repair_high = risk_score.total_repair_cost_high if hasattr(risk_score, 'total_repair_cost_high') else 0
        repair_cost_avg = round((repair_low + repair_high) / 2)
        
        return {
            "recommended_offer": recommended_offer,
            "discount_from_ask": discount_from_ask,
            "discount_percentage": round(discount_percentage, 1),
            "repair_cost_avg": repair_cost_avg,
            "risk_discount": round(risk_discount),
            "transparency_discount": round(transparency_discount),
            "discount_breakdown": {
                "repair_costs": cost_discount,
                "risk_premium": risk_discount,
                "transparency_issues": transparency_discount,
                "market_adjustment": market_adjustment,
                "buyer_sentiment": sentiment_adjustment,
                "safety_buffer": safety_adjustment,
                "trauma_buffer": buffer_adjustment
            },
            "market_context": market_context,
            "contingencies": contingencies,
            "escalation_cap": min(property_price, buyer_profile.max_budget or property_price),
            "walk_away_price": walk_away_price,
            "walk_away_basis": "asking minus the low end of documented repairs and the hidden-issue reserve",
            "confidence_level": self._calculate_confidence(risk_score, cross_ref)
        }
    
    def _generate_inspection_priorities(
        self,
        inspection_doc: PropertyDocument,
        risk_score: PropertyRiskScore,
        buyer_profile: BuyerProfile
    ) -> Dict[str, Any]:
        """Generate prioritized inspection checklist"""
        
        must_inspect = []
        should_inspect = []
        optional_inspect = []
        
        for cat_score in risk_score.category_scores:
            if cat_score.score == 0:
                continue
            
            category_name = cat_score.category.value
            
            # Categorize by priority
            if cat_score.score > 60 or cat_score.safety_concern:
                must_inspect.append({
                    "category": category_name,
                    "reason": f"High risk score ({cat_score.score:.0f}/100)" if cat_score.score > 60 
                             else "Safety concern",
                    "specialist": cat_score.requires_specialist,
                    "est_cost": f"${cat_score.estimated_cost_low:,.0f}-${cat_score.estimated_cost_high:,.0f}"
                })
            elif cat_score.score > 30:
                should_inspect.append({
                    "category": category_name,
                    "reason": f"Moderate risk ({cat_score.score:.0f}/100)",
                    "specialist": cat_score.requires_specialist,
                    "est_cost": f"${cat_score.estimated_cost_low:,.0f}-${cat_score.estimated_cost_high:,.0f}"
                })
            else:
                optional_inspect.append({
                    "category": category_name,
                    "reason": "Low risk, standard inspection coverage"
                })
        
        # Add buyer deal-breakers to must-inspect
        for deal_breaker in buyer_profile.deal_breakers:
            if not any(item['category'] == deal_breaker for item in must_inspect):
                must_inspect.append({
                    "category": deal_breaker,
                    "reason": "Buyer-specified deal-breaker",
                    "specialist": True,
                    "est_cost": "TBD"
                })
        
        return {
            "must_inspect": must_inspect,
            "should_inspect": should_inspect,
            "optional": optional_inspect,
            "estimated_inspection_cost": len(must_inspect) * 500 + len(should_inspect) * 300
        }
    
    def _generate_negotiation_strategy(
        self,
        property_price: float,
        risk_score: PropertyRiskScore,
        cross_ref: CrossReferenceReport,
        buyer_profile: BuyerProfile,
        offer_strategy: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Generate tactical negotiation approach"""
        offer_strategy = offer_strategy or {}
        
        # Determine negotiation posture
        if risk_score.risk_tier == "CRITICAL":
            posture = "HARD - Walk away or demand major concessions"
        elif len(cross_ref.contradictions) > 3:
            posture = "FIRM - Seller transparency issues give strong leverage"
        elif risk_score.risk_tier == "HIGH":
            posture = "FIRM - Significant issues warrant price reduction"
        elif risk_score.risk_tier == "MODERATE":
            posture = "BALANCED - Some leverage, negotiate repair credits"
        else:
            posture = "FLEXIBLE - Minor issues, standard negotiation"
        
        # Key talking points
        talking_points = []
        
        if cross_ref.contradictions:
            talking_points.append(
                f"Seller failed to disclose {len(cross_ref.contradictions)} issue(s) found during inspection"
            )
        
        if risk_score.total_repair_cost_high > property_price * 0.05:
            talking_points.append(
                f"Inspection revealed ${risk_score.total_repair_cost_high:,.0f} in necessary repairs "
                f"({risk_score.total_repair_cost_high/property_price*100:.1f}% of purchase price)"
            )
        
        for deal_breaker in risk_score.deal_breakers:
            talking_points.append(f"Critical issue: {deal_breaker}")
        
        # Negotiation options
        options = {
            "option_1_price_reduction": {
                "ask": risk_score.total_repair_cost_high,
                "fallback": risk_score.total_repair_cost_low,
                "rationale": "Full cost of repairs"
            },
            "option_2_repair_credit": {
                "ask": risk_score.total_repair_cost_high * 0.8,
                "fallback": risk_score.total_repair_cost_low * 0.8,
                "rationale": "Partial repair credit at closing"
            },
            "option_3_seller_repairs": {
                "must_fix": [item for item in risk_score.deal_breakers],
                "optional_fix": risk_score.negotiation_items[:3],
                "rationale": "Seller addresses critical items before close"
            }
        }
        
        return {
            "posture": posture,
            "talking_points": talking_points,
            "negotiation_options": options,
            "leverage_score": self._calculate_leverage(risk_score, cross_ref),
            "walk_away_threshold": offer_strategy.get('walk_away_price', risk_score.walk_away_threshold),
            "timeline": {
                "inspection_period": "10 days" if risk_score.risk_tier in ["HIGH", "CRITICAL"] else "7 days",
                "response_deadline": "3 business days after inspection report"
            }
        }
    
    def _generate_decision_framework(
        self,
        property_price: float,
        risk_score: PropertyRiskScore,
        cross_ref: CrossReferenceReport,
        buyer_profile: BuyerProfile,
        offer_strategy: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Generate decision tree for buyer"""
        offer_strategy = offer_strategy or {}
        
        # Immediate decisions
        if len(risk_score.deal_breakers) > 2:
            recommendation = "WALK AWAY - Multiple critical deal-breakers present"
            confidence = 0.95
        elif risk_score.risk_tier == "CRITICAL":
            recommendation = "WALK AWAY - Risk exceeds acceptable threshold"
            confidence = 0.90
        elif getattr(cross_ref, 'transparency_applicable', True) and cross_ref.transparency_score < 30:
            recommendation = "STRONG CAUTION - Seller transparency is very concerning"
            confidence = 0.85
        elif risk_score.buyer_adjusted_score > 70:
            recommendation = "NEGOTIATE HARD - Significant issues but deal may work with major price reduction"
            confidence = 0.75
        elif risk_score.buyer_adjusted_score > 45:
            recommendation = "PROCEED WITH CAUTION - Address issues through negotiation or repair credits"
            confidence = 0.70
        else:
            recommendation = "PROCEED - Typical issues for property type and age"
            confidence = 0.80
        
        # Scenario analysis
        scenarios = {
            "best_case": {
                "seller_response": "Accepts price reduction",
                "final_price": offer_strategy.get('walk_away_price', risk_score.walk_away_threshold),
                "total_investment": "final_price + low_repair_costs",
                "outcome": "Good deal with manageable repairs"
            },
            "likely_case": {
                "seller_response": "Counters with partial credit",
                "final_price": property_price - (risk_score.total_repair_cost_high * 0.5),
                "total_investment": "final_price + half_repair_costs",
                "outcome": "Fair deal, split repair costs"
            },
            "worst_case": {
                "seller_response": "Refuses concessions",
                "final_price": property_price,
                "total_investment": "full_price + full_repair_costs",
                "outcome": "Walk away or overpay significantly"
            }
        }
        
        return {
            "recommendation": recommendation,
            "confidence": confidence,
            "scenarios": scenarios,
            "key_decision_points": {
                "inspection_findings": "Confirmed via professional inspection",
                "seller_response": "Gauge willingness to negotiate",
                "max_total_cost": buyer_profile.max_budget,
                "deal_breakers_present": len(risk_score.deal_breakers) > 0
            }
        }
    
    def _calculate_confidence(
        self,
        risk_score: PropertyRiskScore,
        cross_ref: CrossReferenceReport
    ) -> float:
        """Calculate confidence in analysis (0-1)"""
        confidence = 0.8  # Base confidence
        
        # Reduce confidence if limited data
        if cross_ref.total_disclosures < 5:
            confidence -= 0.1
        
        if cross_ref.total_findings < 5:
            confidence -= 0.1
        
        # Increase confidence with good transparency
        if cross_ref.transparency_score > 80:
            confidence += 0.1
        
        return max(0.5, min(1.0, confidence))
    
    def _calculate_leverage(
        self,
        risk_score: PropertyRiskScore,
        cross_ref: CrossReferenceReport
    ) -> float:
        """Calculate buyer's negotiation leverage (0-100)"""
        leverage = 50.0  # Base leverage
        
        # Increase leverage with issues
        leverage += risk_score.overall_risk_score * 0.3
        
        # Major boost for contradictions (seller dishonesty)
        leverage += len(cross_ref.contradictions) * 5
        
        # Boost for undisclosed issues
        leverage += len(cross_ref.undisclosed_issues) * 3
        
        return min(100, leverage)
    
    def generate_report(self, analysis: PropertyAnalysis) -> str:
        """Generate comprehensive text report"""
        lines = []
        lines.append("=" * 100)
        lines.append(" " * 35 + "OFFERWISE PROPERTY ANALYSIS")
        lines.append("=" * 100)
        lines.append(f"\nProperty: {analysis.property_address}")
        lines.append(f"Analysis Date: {analysis.analysis_date}")
        
        # Executive Summary
        lines.append("\n" + "=" * 100)
        lines.append("EXECUTIVE SUMMARY")
        lines.append("=" * 100)
        lines.append(f"\nRisk Tier: {analysis.risk_score.risk_tier}")
        lines.append(f"Overall Risk Score: {analysis.risk_score.overall_risk_score:.1f}/100")
        lines.append(f"Buyer-Adjusted Risk: {analysis.risk_score.buyer_adjusted_score:.1f}/100")
        lines.append(f"Seller Transparency: {analysis.cross_reference.transparency_score:.0f}/100")
        lines.append(f"\nRecommendation: {analysis.decision_framework['recommendation']}")
        lines.append(f"Confidence: {analysis.decision_framework['confidence']*100:.0f}%")
        
        # Offer Strategy
        lines.append("\n" + "=" * 100)
        lines.append("OFFER STRATEGY")
        lines.append("=" * 100)
        offer = analysis.offer_strategy
        lines.append(f"\nRecommended Offer: ${offer['recommended_offer']:,.0f}")
        lines.append(f"Discount from Ask: ${offer['discount_from_ask']:,.0f} ({offer['discount_percentage']:.1f}%)")
        lines.append(f"Walk-Away Threshold: ${offer['walk_away_price']:,.0f}")
        
        # Risk Scorecard
        lines.append("\n" + "=" * 100)
        lines.append("RISK SCORECARD")
        lines.append("=" * 100)
        lines.append(f"\n{'Category':<30} {'Score':<10} {'Cost Range':<25} {'Status'}")
        lines.append("-" * 100)
        for cat_score in analysis.risk_score.category_scores:
            if cat_score.score > 0:
                cost_range = f"${cat_score.estimated_cost_low:,.0f}-${cat_score.estimated_cost_high:,.0f}"
                status = "⚠ CRITICAL" if cat_score.safety_concern else "Moderate"
                lines.append(f"{cat_score.category.value:<30} {cat_score.score:>5.1f}/100  {cost_range:<25} {status}")
        
        lines.append(f"\n{'TOTAL ESTIMATED REPAIRS':<30} {'':10} "
                    f"${analysis.risk_score.total_repair_cost_low:,.0f}-"
                    f"${analysis.risk_score.total_repair_cost_high:,.0f}")
        
        # Cross-Reference Findings
        if analysis.cross_reference.contradictions or analysis.cross_reference.undisclosed_issues:
            lines.append("\n" + "=" * 100)
            lines.append("DISCLOSURE ISSUES")
            lines.append("=" * 100)
            
            if analysis.cross_reference.contradictions:
                lines.append(f"\n⚠ {len(analysis.cross_reference.contradictions)} CONTRADICTION(S) FOUND")
                for match in analysis.cross_reference.contradictions[:3]:
                    lines.append(f"  • {match.explanation}")
            
            if analysis.cross_reference.undisclosed_issues:
                lines.append(f"\n⚠ {len(analysis.cross_reference.undisclosed_issues)} UNDISCLOSED ISSUE(S)")
                for match in analysis.cross_reference.undisclosed_issues[:3]:
                    lines.append(f"  • {match.explanation}")
        
        # Negotiation Strategy
        lines.append("\n" + "=" * 100)
        lines.append("NEGOTIATION STRATEGY")
        lines.append("=" * 100)
        neg = analysis.negotiation_strategy
        lines.append(f"\nPosture: {neg['posture']}")
        lines.append(f"Leverage Score: {neg['leverage_score']:.0f}/100")
        lines.append("\nKey Talking Points:")
        for point in neg['talking_points'][:5]:
            lines.append(f"  • {point}")
        
        return '\n'.join(lines)


# ============================================================================
# USAGE EXAMPLE WITH COMPLETE WORKFLOW
# ============================================================================

if __name__ == "__main__":
    # Initialize intelligence system
    intelligence = OfferWiseIntelligence()
    
    # Sample documents (in production, these come from PDF extraction)
    seller_disclosure = """
    SELLER'S DISCLOSURE STATEMENT
    Property: 456 Oak Avenue, San Jose, CA 95120
    Date: November 15, 2024
    
    FOUNDATION & STRUCTURE
    1. Foundation cracks? [ ] Yes [X] No
    2. Structural issues? [ ] Yes [X] No
    
    ROOF & EXTERIOR
    3. Roof leaks? [ ] Yes [X] No
    4. Window problems? [X] Yes [ ] No
       Explanation: One window in bedroom has minor crack, cosmetic only
    
    PLUMBING
    5. Plumbing issues? [X] Yes [ ] No
       Explanation: Kitchen faucet drips occasionally, needs washer replacement
    6. Sewer line problems? [ ] Yes [X] No
    
    ENVIRONMENTAL
    7. Lead paint? [ ] Yes [X] No
    8. Asbestos? [ ] Yes [X] No
    """
    
    inspection_report = """
    RESIDENTIAL INSPECTION REPORT
    Property: 456 Oak Avenue, San Jose, CA 95120
    Inspection Date: December 10, 2024
    Inspector: John Smith, License #12345
    
    FOUNDATION - SIGNIFICANT CONCERNS
    Multiple diagonal cracks observed in foundation walls, particularly southeast corner.
    Cracks are 3/8 inch wide and show signs of active movement. Water intrusion evident.
    This is a major structural concern requiring immediate structural engineer evaluation.
    Estimated repair cost: $35,000 - $75,000
    RECOMMENDATION: Structural engineer evaluation REQUIRED before closing
    
    ROOF - MODERATE CONCERNS
    Composition shingle roof showing significant wear. Age estimated 18-20 years.
    Multiple areas of granule loss. Several damaged/missing shingles on north slope.
    Life expectancy: 2-4 years maximum.
    Estimated replacement cost: $15,000 - $22,000
    RECOMMENDATION: Budget for replacement within 2 years
    
    PLUMBING - CRITICAL ISSUE
    Main sewer line shows severe root intrusion throughout via camera inspection.
    Multiple sections heavily compromised. High risk of complete failure.
    Partial blockage currently present.
    Estimated repair cost: $12,000 - $25,000 for full replacement
    RECOMMENDATION: Immediate replacement of affected sections
    
    ELECTRICAL - MINOR CONCERNS
    Electrical panel adequate but near capacity. Some outlets lack GFCI protection
    in bathrooms and kitchen. Otherwise functional.
    Estimated cost: $800 - $1,500 for GFCI upgrades
    
    INTERIOR - MINOR ISSUES
    Bedroom window shows crack in glass as disclosed by seller.
    Kitchen faucet drips as disclosed.
    """
    
    # Define buyer profile
    buyer = BuyerProfile(
        max_budget=950000,
        repair_tolerance="moderate",
        ownership_duration="7-10",
        biggest_regret="hidden_issues",
        replaceability="somewhat_unique",
        deal_breakers=["foundation", "insurance"]
    )
    
    # Run complete analysis
    logger.info("\n" + "=" * 100)
    logger.info("RUNNING OFFERWISE INTELLIGENCE SYSTEM")
    logger.info("=" * 100 + "\n")
    
    analysis = intelligence.analyze_property(
        seller_disclosure_text=seller_disclosure,
        inspection_report_text=inspection_report,
        property_price=925000,
        buyer_profile=buyer,
        property_address="456 Oak Avenue, San Jose, CA 95120"
    )
    
    # Generate and print comprehensive report
    report = intelligence.generate_report(analysis)
    logger.info(report)
    
    logger.info("\n\n" + "=" * 100)
    logger.info("DETAILED OFFER STRATEGY")
    logger.info("=" * 100)
    logger.info(json.dumps(analysis.offer_strategy, indent=2))
