"""test_week2_numbers_users_act_on.py — v5.89.355

Week 2 of the 2026-12-24 review: the numbers a buyer acts on must trace to the
document or to one of three anchors (asking, the itemized offer, the ceiling).
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _src(rel):
    with open(os.path.join(HERE, rel), encoding='utf-8') as f:
        return f.read()


class _F:
    def __init__(self, category, description, severity='moderate'):
        self.category, self.description, self.severity = category, description, severity


class TestPredictions(unittest.TestCase):
    def setUp(self):
        from predictive_engine import PredictiveIssueEngine
        self.e = PredictiveIssueEngine()

    def test_cosmetic_findings_do_not_predict(self):
        for cat, d in [('interior', 'Stained grout at the shower surround'),
                       ('electrical', 'Panel cover screw missing'),
                       ('roof_exterior', 'Normal wear noted on asphalt shingles'),
                       ('exterior', 'To prevent water penetration, caulk is needed at the trim')]:
            self.assertEqual(self.e.predict_hidden_issues([_F(cat, d, 'major')]), [], d)

    def test_inspector_risk_language_still_predicts(self):
        p = self.e.predict_hidden_issues([_F('interior', 'Water stains observed on the ceiling below the upstairs bath', 'major')])
        self.assertEqual([x.predicted_issue for x in p], ['Hidden mold growth'])
        p = self.e.predict_hidden_issues([_F('electrical', 'Double-tapped breaker observed in the main panel')])
        self.assertEqual([x.predicted_issue for x in p], ['Hidden electrical wiring problems'])

    def test_no_invented_sample_counts_and_capped_probability(self):
        for corrs in self.e.issue_correlations.values():
            for c in corrs:
                self.assertEqual((c.sample_size, c.co_occurrence_count), (0, 0))
        p = self.e.predict_hidden_issues([_F('interior', 'Active leak and elevated moisture readings at the subfloor', 'critical')], {'age': 60})
        self.assertTrue(p)
        self.assertLessEqual(max(x.probability for x in p), 0.85)
        self.assertEqual(p[0].similar_cases_count, 0)


class TestOfferAnchors(unittest.TestCase):
    def test_no_percentage_of_asking_in_strategic_options(self):
        src = _src('strategic_options.py')
        self.assertNotRegex(src, r"property_price \* [01]\.\d")
        self.assertNotIn('% of asking', src)
        self.assertNotIn('title="The Investor Wholesale Strategy"', src)

    def test_options_quote_recommended_offer_and_ceiling(self):
        from strategic_options import StrategicOptionsGenerator
        g = StrategicOptionsGenerator()
        for score in (95, 80, 60, 30):
            opts = g.generate_options(offer_score=score, findings_count=5, transparency_score=70,
                                      total_repair_costs=12000, property_price=900000,
                                      buyer_profile={'max_budget': None, 'biggest_regret': ''},
                                      recommended_offer=870000, walk_away_price=885000)
            dollars = re.findall(r"\$([\d,]+)", ' '.join(t for o in opts for t in o.tactics))
            nums = {int(d.replace(',', '')) for d in dollars}
            # asking, itemized offer, ceiling, offer plus repairs (conditional), asking minus repairs (pre-negotiated)
            allowed = {900000, 870000, 885000, 870000 + 12000, 900000 - 12000, 12000, 2500, 10000, 500, 800, 5000}
            stray = {n for n in nums if n not in allowed and n > 1000}
            self.assertEqual(stray, set(), f"score={score}: {stray}")

    def test_walk_away_is_itemized_not_percent(self):
        src = _src('risk_scoring_model.py')
        i = src.index('def _calculate_walk_away_threshold')
        self.assertNotIn('property_price * 0.', src[i:i + 1500])
        oi = _src('offerwise_intelligence.py')
        self.assertIn('walk_away_price = property_price - cost_low - risk_discount + market_adjustment', oi)
        self.assertIn('"walk_away_basis"', oi)

    def test_tier_from_property_score(self):
        from risk_scoring_model import RiskScoringModel, BuyerProfile
        from document_parser import InspectionFinding, IssueCategory, Severity
        m = RiskScoringModel()
        fs = [InspectionFinding(category=IssueCategory.PLUMBING, severity=Severity.MODERATE, location='k',
                                description='Dripping faucet at kitchen sink', recommendation='repair')]
        tiers = set()
        for tol, regret in (('low', 'hidden_issues'), ('high', 'lose_house'), ('moderate', 'overpay')):
            b = BuyerProfile(max_budget=0, repair_tolerance=tol, ownership_duration='3-7', biggest_regret=regret,
                             replaceability='somewhat_unique', deal_breakers=[])
            tiers.add(m.calculate_risk_score(fs, None, 800000, b).risk_tier)
        self.assertEqual(len(tiers), 1, tiers)


class TestReaderAndVerification(unittest.TestCase):
    def test_extractor_uses_ai_json_at_temperature_zero(self):
        src = _src('document_parser.py')
        i = src.index('def _ai_extract_chunk')
        body = src[i:i + 6000]
        self.assertIn('call_ai_json(', body)
        self.assertIn('temperature=0', body)
        self.assertIn('max_tokens_ceiling=16000', body)
        self.assertNotIn('client.messages.create(', body)

    def test_failed_reader_does_not_fall_back_to_keywords(self):
        src = _src('document_parser.py')
        self.assertIn("doc.extraction_method = 'ai_failed'", src)
        self.assertIn("'ai_failed'", _src('analysis_routes.py'))

    def test_external_verification_sees_whole_disclosure_and_quotes(self):
        src = _src('analysis_ai_helper.py')
        self.assertIn('_compact(seller_disclosure_text)[:60000]', src)
        self.assertIn('"seller_quote"', src)
        self.assertIn('Do NOT report omissions', src)
        v = _src('ai_output_validator.py')
        self.assertIn('CONTRADICTION_UNGROUNDED', v)

    def test_dead_ai_calls_are_gone(self):
        self.assertFalse(os.path.exists(os.path.join(HERE, 'hybrid_ai.py')))
        oi = _src('offerwise_intelligence.py')
        self.assertNotIn('from hybrid_ai import', oi)
        self.assertNotIn('verify_finding_against_source(', oi)
        self.assertIn('detect_buyer_concerns(buyer_profile.biggest_regret, None)', oi)

    def test_digital_pdf_is_not_treated_as_ocr_noise(self):
        from analysis_ai_helper import AnalysisAIHelper
        h = AnalysisAIHelper.__new__(AnalysisAIHelper)
        path = os.path.join(HERE, 'test_corpus', 'regression_edgemont', 'inspection_client.txt')
        with open(path, encoding='utf-8', errors='ignore') as f:
            text = f.read()
        self.assertGreaterEqual(h._ocr_quality_score(text), 0.95)
        self.assertLess(h._ocr_quality_score('Th3 r00f 1s l3ak1ng l o o k at th1s w a l l'), 0.5)

    def test_confidence_scorer_reads_real_keys(self):
        from confidence_scorer import ConfidenceScorer
        s = ConfidenceScorer()
        analysis = {'risk_score': {'category_scores': [{'finding_count': 3, 'score': 40,
                                                        'estimated_cost_low': 1000, 'estimated_cost_high': 2000}],
                                   'overall_risk_score': 40, 'risk_tier': 'MODERATE'},
                    'property_price': 500000}
        self.assertGreater(s._score_extraction(analysis), 20)


class TestCrossReferenceCounting(unittest.TestCase):
    def test_one_denial_is_one_contradiction(self):
        import datetime
        from document_parser import PropertyDocument, DisclosureItem, InspectionFinding, IssueCategory, Severity
        from cross_reference_engine import CrossReferenceEngine
        from fast_cross_reference_engine import FastCrossReferenceEngine
        now = datetime.datetime.utcnow()
        disc = PropertyDocument(property_address='1 Main', document_type='disclosure', parse_date=now,
                                disclosure_items=[DisclosureItem(category='plumbing', question='Plumbing defects?', disclosed=False)])
        insp = PropertyDocument(property_address='1 Main', document_type='inspection', parse_date=now,
                                inspection_findings=[InspectionFinding(category=IssueCategory.PLUMBING, severity=s, location='x',
                                                                       description=f'plumbing leak {i} at supply line', recommendation='fix')
                                                     for i, s in enumerate([Severity.MINOR, Severity.MAJOR, Severity.MINOR, Severity.MODERATE])])
        for Eng in (CrossReferenceEngine, FastCrossReferenceEngine):
            rep = Eng().cross_reference(disc, insp)
            self.assertEqual(len(rep.contradictions), 1, Eng.__name__)
            self.assertEqual(rep.contradictions[0].inspection_finding.severity, Severity.MAJOR)
            self.assertGreater(rep.transparency_score, 0)


if __name__ == '__main__':
    unittest.main()
