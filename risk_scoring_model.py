"""
OfferWise Risk Scoring Model
Quantifiable, weighted risk assessment across property categories.
Adjusts based on buyer profile to personalize risk perception.
"""

from dataclasses import dataclass
from typing import List, Dict, Optional
from enum import Enum
import re
from document_parser import InspectionFinding, Severity, IssueCategory
from cross_reference_engine import CrossReferenceReport


class RiskCategory(Enum):
    """Major risk assessment categories"""
    FOUNDATION_STRUCTURE = "foundation_structure"
    ROOF_EXTERIOR = "roof_exterior"
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    HVAC_SYSTEMS = "hvac_systems"
    ENVIRONMENTAL = "environmental"
    LEGAL_TITLE = "legal_title"
    INSURANCE_HOA = "insurance_hoa"
    # v5.89.338: findings that are none of the above (insulation, appliances,
    # irrigation, interior, fireplace...). Previously these were silently scored
    # as FOUNDATION_STRUCTURE.
    GENERAL = "general"


# v5.89.338: severity ceilings. A category's score can never exceed the band of
# its WORST finding. Before this, severity points were simply summed, so four
# moderate findings (4 x 15 x 1.5 weight = 90) read as "CRITICAL" and unlocked a
# hard-coded $25k-60k foundation cost — with no critical finding anywhere.
SEVERITY_SCORE_CEILING = {
    Severity.CRITICAL: 100.0,
    Severity.MAJOR: 74.0,
    Severity.MODERATE: 49.0,
    Severity.MINOR: 24.0,
    Severity.INFORMATIONAL: 0.0,
}

# RiskCategory -> repair_cost_estimator.BASELINE_COSTS key
_BASELINE_KEY = {
    "foundation_structure": "foundation",
    "roof_exterior": "roof",
    "plumbing": "plumbing",
    "electrical": "electrical",
    "hvac_systems": "hvac",
    "environmental": "environmental",
    "legal_title": "permits",
    "insurance_hoa": "general",
    "general": "general",
}


def baseline_cost_for_finding(category_value: str, severity_value: str, trade: str = ''):
    """Per-FINDING national baseline (low, high). v5.89.341: priced by TRADE when the
    finding carries one (trades.py) — a loose vent escutcheon is an exterior-trim item,
    not a plumbing repipe. Falls back to the coarse category table. Single source
    shared with repair_cost_estimator so the risk totals and the itemized breakdown
    are built from the same numbers. Informational -> (0, 0)."""
    if severity_value == Severity.INFORMATIONAL.value:
        return 0.0, 0.0
    try:
        from trades import trade_cost, TRADES, trade_for_category
        if trade not in TRADES:
            trade = trade_for_category(category_value)
        return trade_cost(trade, severity_value)
    except Exception:
        pass
    try:
        from repair_cost_estimator import BASELINE_COSTS
    except Exception:
        return 0.0, 0.0
    key = _BASELINE_KEY.get(category_value, "general")
    table = BASELINE_COSTS.get(key, BASELINE_COSTS["general"])
    low, high = table.get(severity_value, table["moderate"])
    return float(low), float(high)


@dataclass
class CategoryRiskScore:
    """Risk score for a single category"""
    category: RiskCategory
    score: float  # 0-100
    severity_breakdown: Dict[str, int]  # Count by severity
    estimated_cost_low: float
    estimated_cost_high: float
    key_issues: List[str]
    requires_specialist: bool
    safety_concern: bool
    affects_insurability: bool
    affects_resale: bool
    costs_are_estimates: bool = True  # v5.55.8: True = industry estimate, False = from document


@dataclass
class PropertyRiskScore:
    """Complete risk assessment for a property"""
    property_address: str
    overall_risk_score: float  # 0-100, weighted composite
    category_scores: List[CategoryRiskScore]
    total_repair_cost_low: float
    total_repair_cost_high: float
    deal_breakers: List[str]  # Critical issues that should stop the deal
    negotiation_items: List[str]  # Items that justify price reduction
    walk_away_threshold: float  # Price above which deal doesn't make sense
    buyer_adjusted_score: float  # Risk score adjusted for buyer's profile
    risk_tier: str  # "LOW", "MODERATE", "HIGH", "CRITICAL"


@dataclass
class BuyerProfile:
    """Buyer's risk tolerance and preferences"""
    max_budget: float
    repair_tolerance: str  # "low", "moderate", "high"
    ownership_duration: str  # "<3", "3-7", "7-10", "10+"
    biggest_regret: str  # "overpay", "lose_house", "hidden_issues"
    replaceability: str  # "easy", "somewhat_unique", "very_rare"
    deal_breakers: List[str]  # e.g., "foundation", "insurance", "hoa"


class RiskScoringModel:
    """
    Quantitative risk scoring system.
    Produces reproducible, weighted scores based on inspection findings.
    """

    def __init__(self):
        self.category_weights = self._load_category_weights()
        self.severity_multipliers = self._load_severity_multipliers()
        self.cost_impact_thresholds = self._load_cost_thresholds()

    def _load_category_weights(self) -> Dict[RiskCategory, float]:
        """
        Relative importance of each category.
        Higher weight = bigger impact on overall score.
        """
        return {
            RiskCategory.FOUNDATION_STRUCTURE: 1.5,  # Most critical
            RiskCategory.ROOF_EXTERIOR: 1.2,
            RiskCategory.PLUMBING: 1.1,
            RiskCategory.ELECTRICAL: 1.3,  # Safety implications
            RiskCategory.HVAC_SYSTEMS: 1.0,
            RiskCategory.ENVIRONMENTAL: 1.4,  # Can be deal-breakers
            RiskCategory.LEGAL_TITLE: 1.5,  # Can block sale
            RiskCategory.INSURANCE_HOA: 1.2,  # Affects affordability
            RiskCategory.GENERAL: 0.8,  # Misc items — real, but rarely deal-shaping
        }

    def _load_severity_multipliers(self) -> Dict[Severity, float]:
        """Base score multiplier by severity level"""
        return {
            Severity.CRITICAL: 45.0,  # Increased from 25 - critical issues should dominate
            Severity.MAJOR: 28.0,     # Increased from 15 - major issues are serious
            Severity.MODERATE: 15.0,  # Increased from 8 - moderate still matters
            Severity.MINOR: 5.0,      # Increased from 3 - minor adds up
            Severity.INFORMATIONAL: 0.0
        }

    def _load_cost_thresholds(self) -> Dict[str, float]:
        """Cost thresholds as percentage of purchase price"""
        return {
            'minor': 0.01,      # < 1% of price
            'moderate': 0.03,   # 1-3% of price
            'significant': 0.05, # 3-5% of price
            'major': 0.10       # > 5% of price
        }

    def calculate_risk_score(
        self,
        findings: List[InspectionFinding],
        cross_ref_report: Optional[CrossReferenceReport],
        property_price: float,
        buyer_profile: Optional[BuyerProfile] = None,
        zip_code: str = ''
    ) -> PropertyRiskScore:
        """
        Calculate comprehensive risk score for a property.
        
        Args:
            findings: List of inspection findings
            cross_ref_report: Cross-reference analysis (optional but recommended)
            property_price: Purchase price
            buyer_profile: Buyer's preferences and constraints
            
        Returns:
            PropertyRiskScore with detailed breakdown
        """
        
        # Group findings by category
        category_findings = self._group_by_category(findings)

        # v5.89.339: metro multiplier so the category totals (which drive the offer
        # math and the "$X avg" header) are the SAME numbers as the itemized
        # repair_estimate breakdown. Before, the header said $31K avg while the
        # card under it said $17K-$29K, because one applied the ZIP rate and the
        # other did not.
        self._zip_multiplier = 1.0
        if zip_code:
            try:
                from repair_cost_estimator import _get_zip_multiplier
                self._zip_multiplier = float(_get_zip_multiplier(zip_code)[0] or 1.0)
            except Exception:
                self._zip_multiplier = 1.0

        # Score each category
        category_scores = []
        total_cost_low = 0.0
        total_cost_high = 0.0
        
        for category in RiskCategory:
            cat_findings = category_findings.get(category, [])
            cat_score = self._score_category(category, cat_findings, property_price)
            category_scores.append(cat_score)
            # DEFENSIVE: Handle None values in cost estimates
            cost_low = cat_score.estimated_cost_low if cat_score.estimated_cost_low is not None else 0.0
            cost_high = cat_score.estimated_cost_high if cat_score.estimated_cost_high is not None else 0.0
            total_cost_low += cost_low
            total_cost_high += cost_high
        
        # Calculate weighted overall score
        overall_score = self._calculate_weighted_score(category_scores)
        
        # Apply cross-reference adjustments
        if cross_ref_report:
            overall_score = self._apply_transparency_adjustment(
                overall_score, 
                cross_ref_report
            )
        
        # Identify deal-breakers and negotiation items
        deal_breakers = self._identify_deal_breakers(category_scores, buyer_profile)
        negotiation_items = self._identify_negotiation_items(category_scores, property_price)
        
        # Calculate walk-away threshold
        walk_away = self._calculate_walk_away_threshold(
            property_price,
            total_cost_high,
            overall_score,
            buyer_profile
        )
        
        # Apply buyer profile adjustments
        buyer_adjusted_score = overall_score
        if buyer_profile:
            buyer_adjusted_score = self._adjust_for_buyer_profile(
                overall_score,
                category_scores,
                buyer_profile
            )
        
        # Determine risk tier from the PROPERTY's score (v5.89.355). The tier
        # drives contingencies, the negotiation posture and the inspection
        # window; multiplying it by buyer psychology (1.3x for low tolerance,
        # 0.7x for "afraid of losing the house") made the same house a
        # different tier for different buyers. buyer_adjusted_score is still
        # reported as its own field for the Match section.
        risk_tier = self._determine_risk_tier(overall_score)
        # Three or more deal-breaker categories is CRITICAL whatever the
        # average says; an average hides a house where several systems have
        # failed. This is a property fact, not a buyer multiplier.
        if len(deal_breakers) >= 3 and risk_tier != "CRITICAL":
            risk_tier = "CRITICAL"
        
        return PropertyRiskScore(
            property_address="",  # To be filled by caller
            overall_risk_score=overall_score,
            category_scores=category_scores,
            total_repair_cost_low=total_cost_low,
            total_repair_cost_high=total_cost_high,
            deal_breakers=deal_breakers,
            negotiation_items=negotiation_items,
            walk_away_threshold=walk_away,
            buyer_adjusted_score=buyer_adjusted_score,
            risk_tier=risk_tier
        )

    def _group_by_category(
        self, 
        findings: List[InspectionFinding]
    ) -> Dict[RiskCategory, List[InspectionFinding]]:
        """Group findings by risk category"""
        grouped = {cat: [] for cat in RiskCategory}
        
        # Map IssueCategory to RiskCategory
        category_mapping = {
            IssueCategory.FOUNDATION_STRUCTURE: RiskCategory.FOUNDATION_STRUCTURE,
            IssueCategory.ROOF_EXTERIOR: RiskCategory.ROOF_EXTERIOR,
            IssueCategory.PLUMBING: RiskCategory.PLUMBING,
            IssueCategory.ELECTRICAL: RiskCategory.ELECTRICAL,
            IssueCategory.HVAC: RiskCategory.HVAC_SYSTEMS,
            IssueCategory.ENVIRONMENTAL: RiskCategory.ENVIRONMENTAL,
            IssueCategory.LEGAL_TITLE: RiskCategory.LEGAL_TITLE,
            IssueCategory.HOA: RiskCategory.INSURANCE_HOA,
            IssueCategory.GENERAL: RiskCategory.GENERAL,
        }
        
        for finding in findings:
            # v5.89.338: unknown -> GENERAL (was FOUNDATION_STRUCTURE: every
            # unmapped finding inflated the structural score and cost).
            risk_cat = category_mapping.get(finding.category, RiskCategory.GENERAL)
            grouped[risk_cat].append(finding)
        
        return grouped

    def _score_category(
        self,
        category: RiskCategory,
        findings: List[InspectionFinding],
        property_price: float
    ) -> CategoryRiskScore:
        """Calculate risk score for a single category.

        v5.89.338 rules (each one closes a fabrication path seen on real deals):
          * The score is CAPPED by the worst finding's severity band. Quantity of
            small items can raise a score within its band, never promote it into
            "major"/"critical".
          * Cost is per FINDING: document-stated > ML/preset > national baseline by
            (category, severity). There is no score-driven cost floor any more —
            "score >= 75 => $25,000-$60,000" is exactly how a house with a sound
            foundation got a $60k foundation line.
          * key_issues lists EVERY finding (worst first), so any section that shows
            a category cost can also show what is behind it.
        """

        if not findings:
            return CategoryRiskScore(
                category=category,
                score=0.0,
                severity_breakdown={},
                estimated_cost_low=0.0,
                estimated_cost_high=0.0,
                key_issues=[],
                requires_specialist=False,
                safety_concern=False,
                affects_insurability=False,
                affects_resale=False
            )

        sev_rank = {Severity.CRITICAL: 4, Severity.MAJOR: 3, Severity.MODERATE: 2,
                    Severity.MINOR: 1, Severity.INFORMATIONAL: 0}

        base_score = 0.0
        severity_breakdown = {}
        total_cost_low = 0.0
        total_cost_high = 0.0
        key_issues = []
        requires_specialist = False
        safety_concern = False
        has_document_costs = False
        costs_were_estimated = False
        worst = Severity.INFORMATIONAL

        def _short(desc: str) -> str:
            # v5.89.340: no truncation. A finding is a sentence; cutting it mid-way
            # ("...because the control switch wa") turns it into nothing.
            return (desc or '').strip()

        for finding in sorted(findings, key=lambda f: sev_rank.get(f.severity, 0), reverse=True):
            severity = finding.severity if finding.severity in sev_rank else Severity.MODERATE
            if sev_rank[severity] > sev_rank[worst]:
                worst = severity

            base_score += self.severity_multipliers.get(severity, 0.0)
            sev_name = severity.value
            severity_breakdown[sev_name] = severity_breakdown.get(sev_name, 0) + 1

            # Per-finding cost
            f_low = finding.estimated_cost_low or 0.0
            f_high = finding.estimated_cost_high or 0.0
            if f_low > 0 or f_high > 0:
                f_high = f_high or f_low
                f_low = f_low or f_high
                if getattr(finding, 'cost_from_document', False):
                    has_document_costs = True
                else:
                    costs_were_estimated = True
            else:
                f_low, f_high = baseline_cost_for_finding(category.value, severity.value,
                                                          getattr(finding, 'trade', '') or '')
                _m = getattr(self, '_zip_multiplier', 1.0) or 1.0
                f_low, f_high = round(f_low * _m), round(f_high * _m)
                if f_high > 0:
                    costs_were_estimated = True
            total_cost_low += f_low
            total_cost_high += f_high

            if finding.description:
                key_issues.append(_short(finding.description))

            if finding.requires_specialist and severity in [Severity.CRITICAL, Severity.MAJOR]:
                requires_specialist = True
            if finding.safety_concern and severity in [Severity.CRITICAL, Severity.MAJOR]:
                safety_concern = True

        # Cost impact multiplier (relative to price) — still bounded by the ceiling below
        cost_percent = total_cost_high / property_price if property_price > 0 else 0
        if cost_percent > self.cost_impact_thresholds['major']:
            base_score *= 1.8
        elif cost_percent > self.cost_impact_thresholds['significant']:
            base_score *= 1.5
        elif cost_percent > self.cost_impact_thresholds['moderate']:
            base_score *= 1.2

        weighted_score = base_score * self.category_weights[category]
        ceiling = SEVERITY_SCORE_CEILING.get(worst, 49.0)
        normalized_score = max(0.0, min(100.0, weighted_score, ceiling))

        affects_insurability = self._affects_insurability(category, findings)
        affects_resale = self._affects_resale(category, findings)

        return CategoryRiskScore(
            category=category,
            score=normalized_score,
            severity_breakdown=severity_breakdown,
            estimated_cost_low=total_cost_low,
            estimated_cost_high=total_cost_high,
            key_issues=key_issues,
            requires_specialist=requires_specialist,
            safety_concern=safety_concern,
            affects_insurability=affects_insurability,
            affects_resale=affects_resale,
            costs_are_estimates=costs_were_estimated or not has_document_costs
        )

    def _calculate_weighted_score(self, category_scores: List[CategoryRiskScore]) -> float:
        """Calculate overall weighted risk score"""
        total_weighted = 0.0
        total_weight = 0.0
        
        # Only include categories with actual findings
        for cat_score in category_scores:
            if cat_score.score > 0:  # Only count categories with issues
                weight = self.category_weights[cat_score.category]
                total_weighted += cat_score.score * weight
                total_weight += weight
        
        # If no findings at all, return 0
        if total_weight == 0:
            return 0.0
        
        # Calculate average but apply minimum floor for critical issues
        avg_score = total_weighted / total_weight
        
        # If any category has critical findings, ensure overall score reflects that
        has_critical = any(
            cs.severity_breakdown.get('critical', 0) > 0 
            for cs in category_scores
        )
        if has_critical and avg_score < 40:
            avg_score = max(avg_score, 40)  # Floor at 40 for critical issues (was 60 - too aggressive)
        
        return avg_score

    def _apply_transparency_adjustment(
        self,
        base_score: float,
        cross_ref_report: CrossReferenceReport
    ) -> float:
        """Adjust risk score based on seller transparency"""
        
        # Low transparency = higher risk (trust issues)
        if cross_ref_report.transparency_score < 50:
            # Increase risk by up to 20%
            adjustment = (50 - cross_ref_report.transparency_score) / 50 * 0.2
            base_score *= (1 + adjustment)
        
        # High number of contradictions = higher risk
        if len(cross_ref_report.contradictions) > 3:
            base_score *= 1.15
        
        return min(100, base_score)

    def _identify_deal_breakers(
        self,
        category_scores: List[CategoryRiskScore],
        buyer_profile: Optional[BuyerProfile]
    ) -> List[str]:
        """Identify critical issues that should stop the deal"""
        deal_breakers = []
        
        def is_valid_issue_text(text: str, category_name: str) -> bool:
            """Validate that issue text is specific and relevant to the category"""
            text_lower = text.lower()
            
            # Reject if too short
            if len(text) < 30:
                return False
            
            # Reject generic summary phrases
            generic_phrases = [
                'well-maintained',
                'single-family residence',
                'overall condition',
                'executive summary',
                'property summary',
                'age-related maintenance',
                'typical for',
                'normal wear',
                'this property',
                'the property',
                'inspection report',
                'disclosure statement'
            ]
            if any(phrase in text_lower for phrase in generic_phrases):
                return False
            
            # Reject if it's clearly executive summary or overview text
            if text_lower.startswith(('this is', 'the property', 'overall', 'summary', 'executive')):
                return False
            
            # Reject incomplete sentences
            if text.endswith(('requiring.', 'with.', 'and.', 'or.')):
                return False
            
            # Must mention something specific to be valid
            specific_indicators = [
                'crack', 'leak', 'damage', 'deteriorat', 'corrosi', 'rot', 'fail',
                'defect', 'issue', 'concern', 'hazard', 'risk', 'problem',
                'replace', 'repair', 'service', 'inspect', 'evaluat'
            ]
            if not any(indicator in text_lower for indicator in specific_indicators):
                return False
            
            # Category-specific validation
            category_lower = category_name.lower()
            
            if 'foundation' in category_lower or 'structure' in category_lower:
                required_terms = ['foundation', 'crack', 'settlement', 'structural', 'slab', 'basement', 'wall']
                if not any(term in text_lower for term in required_terms):
                    return False
                    
            elif 'roof' in category_lower or 'exterior' in category_lower:
                required_terms = ['roof', 'shingle', 'leak', 'exterior', 'siding', 'gutter', 'flashing']
                if not any(term in text_lower for term in required_terms):
                    return False
                    
            elif 'electrical' in category_lower:
                required_terms = ['electrical', 'panel', 'wiring', 'outlet', 'circuit', 'breaker', 'power']
                if not any(term in text_lower for term in required_terms):
                    return False
                    
            elif 'plumbing' in category_lower:
                required_terms = ['plumb', 'pipe', 'water', 'leak', 'drain', 'sewer', 'heater', 'fixture']
                if not any(term in text_lower for term in required_terms):
                    return False
                    
            elif 'hvac' in category_lower:
                required_terms = ['hvac', 'furnace', 'heating', 'cooling', 'ac', 'air', 'duct', 'heat exchanger']
                if not any(term in text_lower for term in required_terms):
                    return False
            
            return True
        
        # CRITICAL: Ensure ALL categories with CRITICAL severity (75+) are represented
        for cat_score in category_scores:
            if cat_score.score >= 75:  # CRITICAL threshold
                category_name = cat_score.category.value.replace('_', ' ').title()
                
                # Try to find a valid issue from key_issues
                valid_issue_text = None
                if cat_score.key_issues:
                    for issue in cat_score.key_issues:
                        issue_cleaned = issue.strip()
                        
                        # CRITICAL: Strip severity keywords that LLM might have included
                        # Remove "CRITICAL", "MAJOR", "MODERATE", "MINOR" from start
                        severity_pattern = r'^(CRITICAL|MAJOR|MODERATE|MINOR|Critical|Major|Moderate|Minor)[\s:-]*'
                        issue_cleaned = re.sub(severity_pattern, '', issue_cleaned).strip()
                        
                        if is_valid_issue_text(issue_cleaned, category_name):
                            valid_issue_text = issue_cleaned
                            break
                
                if valid_issue_text:
                    # Use the valid specific issue
                    # Make sure first letter is lowercase for natural flow
                    if valid_issue_text[0].isupper() and not valid_issue_text.startswith(category_name):
                        valid_issue_text = valid_issue_text[0].lower() + valid_issue_text[1:]
                    
                    # v5.59.26: Clean up issue text for natural sentence flow
                    # Remove trailing period since we'll add our own sentence structure
                    valid_issue_text = valid_issue_text.rstrip('.')
                    
                    if cat_score.estimated_cost_high > 0:
                        deal_breakers.append(
                            f"{category_name} exhibits {valid_issue_text}. "
                            f"Estimated repair costs range from ${cat_score.estimated_cost_low:,.0f} to ${cat_score.estimated_cost_high:,.0f}. "
                            f"A comprehensive evaluation by a qualified specialist is strongly recommended before proceeding."
                        )
                    else:
                        deal_breakers.append(
                            f"{category_name} exhibits {valid_issue_text}. "
                            f"A comprehensive evaluation by a qualified specialist is strongly recommended before proceeding."
                        )
                else:
                    # No valid specific issue text — describe with the category's own
                    # (finding-backed) cost. v5.89.338: the previous branch REPLACED the
                    # real cost with hard-coded "realistic minimums" ($25k-55k for
                    # foundation etc.) — a fabricated number in a deal-breaker sentence.
                    cost_low = cat_score.estimated_cost_low
                    cost_high = cat_score.estimated_cost_high
                    if cost_high > 0:
                        deal_breakers.append(
                            f"{category_name} exhibits significant deficiencies requiring attention. "
                            f"Estimated repair costs range from ${cost_low:,.0f} to ${cost_high:,.0f}. "
                            f"A comprehensive evaluation by a qualified specialist is strongly recommended before proceeding."
                        )
                    else:
                        deal_breakers.append(
                            f"{category_name} exhibits significant deficiencies based on inspection findings. "
                            f"A comprehensive evaluation by a qualified specialist is strongly recommended before proceeding."
                        )
            
            # Also include critical severity individual findings
            elif cat_score.severity_breakdown.get('critical', 0) > 0:
                category_name = cat_score.category.value.replace('_', ' ').title()
                
                # Find valid issues from the list
                for issue in cat_score.key_issues[:3]:  # Check top 3
                    issue_cleaned = issue.strip()
                    
                    # CRITICAL: Strip severity keywords that LLM might have included
                    severity_pattern = r'^(CRITICAL|MAJOR|MODERATE|MINOR|Critical|Major|Moderate|Minor)[\s:-]*'
                    issue_cleaned = re.sub(severity_pattern, '', issue_cleaned).strip()
                    
                    if is_valid_issue_text(issue_cleaned, category_name):
                        # Make sure first letter is lowercase for natural flow
                        if issue_cleaned[0].isupper():
                            issue_cleaned = issue_cleaned[0].lower() + issue_cleaned[1:]
                        
                        deal_breakers.append(
                            f"{category_name} exhibits {issue_cleaned}. "
                            f"This defect requires immediate attention and professional assessment."
                        )
                        break  # Only add one valid issue per category
        
        # Limit to top 6 most critical
        return deal_breakers[:6]

    def _identify_negotiation_items(
        self,
        category_scores: List[CategoryRiskScore],
        property_price: float
    ) -> List[str]:
        """Identify issues that justify price reduction"""
        negotiation_items = []
        
        for cat_score in category_scores:
            # Cost-based negotiation leverage
            cost_percent = cat_score.estimated_cost_high / property_price if property_price > 0 else 0
            
            if cost_percent > 0.03:  # > 3% of price
                negotiation_items.append(
                    f"{cat_score.category.value}: ${cat_score.estimated_cost_low:,.0f}-"
                    f"${cat_score.estimated_cost_high:,.0f} ({cost_percent*100:.1f}% of price)"
                )
            
            # Major severity items
            if cat_score.severity_breakdown.get('major', 0) > 0:
                for issue in cat_score.key_issues:
                    negotiation_items.append(f"Major issue: {issue}")
        
        return negotiation_items

    def _calculate_walk_away_threshold(
        self,
        property_price: float,
        total_repair_cost: float,
        risk_score: float,
        buyer_profile: Optional[BuyerProfile]
    ) -> float:
        """Calculate the price above which the deal doesn't make sense"""
        
        # v5.89.355: asking minus documented repairs, bounded by the buyer's
        # budget. The 10% / 5% / 3% of asking that used to be subtracted here
        # were flat percentages no line item defends; the offer strategy now
        # publishes the walk-away ceiling it derives from its own components
        # (offerwise_intelligence) and this value is only the fallback.
        threshold = property_price - total_repair_cost
        if buyer_profile and buyer_profile.max_budget:
            threshold = min(threshold, buyer_profile.max_budget)
        
        return max(0, threshold)

    def _adjust_for_buyer_profile(
        self,
        base_score: float,
        category_scores: List[CategoryRiskScore],
        buyer_profile: BuyerProfile
    ) -> float:
        """Adjust risk score based on buyer's risk tolerance and priorities"""
        
        adjusted_score = base_score
        
        # Repair tolerance adjustment
        if buyer_profile.repair_tolerance == "low":
            # Low tolerance = amplify all risks
            adjusted_score *= 1.3
        elif buyer_profile.repair_tolerance == "high":
            # High tolerance = dampen moderate risks
            if base_score < 60:
                adjusted_score *= 0.8
        
        # Biggest regret adjustment
        if buyer_profile.biggest_regret == "hidden_issues":
            # Amplify any undisclosed items
            adjusted_score *= 1.2
        elif buyer_profile.biggest_regret == "lose_house":
            # Suppress minor issues
            if base_score < 50:
                adjusted_score *= 0.7
        
        # Ownership duration adjustment
        if buyer_profile.ownership_duration in ["<3", "3-7"]:
            # Short-term = amplify resale concerns
            for cat_score in category_scores:
                if cat_score.affects_resale and cat_score.score > 40:
                    adjusted_score += 5
        
        return min(100, adjusted_score)

    def _determine_risk_tier(self, score: float) -> str:
        """Convert numeric score to risk tier"""
        if score >= 70:
            return "CRITICAL"
        elif score >= 50:
            return "HIGH"
        elif score >= 30:
            return "MODERATE"
        else:
            return "LOW"

    def _affects_insurability(
        self,
        category: RiskCategory,
        findings: List[InspectionFinding]
    ) -> bool:
        """Determine if issues affect ability to get insurance"""
        if category in [RiskCategory.FOUNDATION_STRUCTURE, RiskCategory.ROOF_EXTERIOR]:
            # Critical foundation or roof issues often block insurance
            return any(f.severity == Severity.CRITICAL for f in findings)
        
        if category == RiskCategory.ENVIRONMENTAL:
            # Environmental issues can block insurance
            return len(findings) > 0
        
        return False

    def _affects_resale(
        self,
        category: RiskCategory,
        findings: List[InspectionFinding]
    ) -> bool:
        """Determine if issues significantly affect resale value"""
        high_impact_categories = [
            RiskCategory.FOUNDATION_STRUCTURE,
            RiskCategory.ROOF_EXTERIOR,
            RiskCategory.ENVIRONMENTAL
        ]
        
        if category in high_impact_categories:
            return any(f.severity in [Severity.CRITICAL, Severity.MAJOR] for f in findings)
        
        return False


# ============================================================================
# USAGE EXAMPLE
# ============================================================================

if __name__ == "__main__":
    from document_parser import DocumentParser, InspectionFinding, Severity, IssueCategory
    
    # Create sample inspection findings
    findings = [
        InspectionFinding(
            category=IssueCategory.FOUNDATION_STRUCTURE,
            severity=Severity.CRITICAL,
            location="South wall",
            description="Multiple vertical cracks in foundation, 1/4 inch wide",
            recommendation="Immediate structural engineer evaluation required",
            estimated_cost_low=25000,
            estimated_cost_high=50000,
            safety_concern=True,
            requires_specialist=True
        ),
        InspectionFinding(
            category=IssueCategory.PLUMBING,
            severity=Severity.MAJOR,
            location="Main sewer line",
            description="Severe root intrusion in sewer line",
            recommendation="Full section replacement needed",
            estimated_cost_low=8000,
            estimated_cost_high=15000,
            requires_specialist=True
        ),
        InspectionFinding(
            category=IssueCategory.ROOF_EXTERIOR,
            severity=Severity.MODERATE,
            location="South slope",
            description="Roof showing typical wear, 3-5 years remaining life",
            recommendation="Budget for replacement",
            estimated_cost_low=12000,
            estimated_cost_high=18000
        ),
    ]
    
    # Create buyer profile
    buyer = BuyerProfile(
        max_budget=1500000,
        repair_tolerance="moderate",
        ownership_duration="7-10",
        biggest_regret="hidden_issues",
        replaceability="somewhat_unique",
        deal_breakers=["foundation", "insurance"]
    )
    
    # Calculate risk score
    model = RiskScoringModel()
    risk_score = model.calculate_risk_score(
        findings=findings,
        cross_ref_report=None,
        property_price=1480000,
        buyer_profile=buyer
    )
    
    # Print results
    print("=" * 80)
    print("OFFERWISE RISK SCORE ANALYSIS")
    print("=" * 80)
    print(f"\nOverall Risk Score: {risk_score.overall_risk_score:.1f}/100")
    print(f"Buyer-Adjusted Score: {risk_score.buyer_adjusted_score:.1f}/100")
    print(f"Risk Tier: {risk_score.risk_tier}")
    print(f"\nEstimated Total Repairs: ${risk_score.total_repair_cost_low:,.0f} - ${risk_score.total_repair_cost_high:,.0f}")
    print(f"Walk-Away Threshold: ${risk_score.walk_away_threshold:,.0f}")
    
    print("\n" + "=" * 80)
    print("CATEGORY BREAKDOWN")
    print("=" * 80)
    for cat_score in risk_score.category_scores:
        if cat_score.score > 0:
            print(f"\n{cat_score.category.value.upper()}: {cat_score.score:.1f}/100")
            print(f"  Severity breakdown: {cat_score.severity_breakdown}")
            print(f"  Est. cost: ${cat_score.estimated_cost_low:,.0f} - ${cat_score.estimated_cost_high:,.0f}")
            print(f"  Safety concern: {cat_score.safety_concern}")
            print(f"  Affects insurability: {cat_score.affects_insurability}")
            if cat_score.key_issues:
                print(f"  Key issues:")
                for issue in cat_score.key_issues:
                    print(f"    - {issue}")
    
    if risk_score.deal_breakers:
        print("\n" + "=" * 80)
        print("DEAL-BREAKERS")
        print("=" * 80)
        for db in risk_score.deal_breakers:
            print(f"  ⚠ {db}")
    
    if risk_score.negotiation_items:
        print("\n" + "=" * 80)
        print("NEGOTIATION LEVERAGE")
        print("=" * 80)
        for item in risk_score.negotiation_items:
            print(f"  • {item}")
