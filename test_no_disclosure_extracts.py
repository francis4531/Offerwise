"""test_no_disclosure_extracts.py — v5.89.361

For an analysis without a seller disclosure, result['transparency_report'] is
present and None (v5.89.121: no fabricated transparency grade). Two places
assumed it was a dict:

  * analysis_routes built the printed report's document extracts with
    `if 'transparency_report' in result_dict: tr.get(...)`. The AttributeError
    was caught and ALL extracts were dropped, so the PDF report lost its
    "Inspection Report · N Findings Extracted" section.
  * negotiation_toolkit.generate_offer_justification_letter used
    analysis.get('transparency_report', {}).get(...), which raises on None.
"""
import os
import warnings

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'test-secret-no-disclosure')

HERE = os.path.dirname(os.path.abspath(__file__))


def _inspection_only_result():
    return {
        'risk_score': {
            'category_scores': [
                {'category': 'foundation_structure',
                 'key_issues': ['Horizontal crack in north foundation wall, 12 ft long'],
                 'costs_are_estimates': True},
                {'category': 'roof_exterior',
                 'key_issues': ['Roof shingles curling at south slope, near end of life']},
                None,  # tolerated
            ],
        },
        'transparency_report': None,  # no seller disclosure supplied
    }


def test_inspection_extracts_survive_without_disclosure():
    from analysis_routes import build_document_extracts
    out = build_document_extracts(_inspection_only_result())
    assert len(out['inspection_extracts']) == 2
    assert out['inspection_extracts'][0]['category'] == 'foundation_structure'
    assert out['disclosure_extracts'] == []


def test_disclosure_red_flags_still_extracted():
    from analysis_routes import build_document_extracts
    result = _inspection_only_result()
    result['transparency_report'] = {'red_flags': [
        {'description': 'Seller said no water intrusion',
         'evidence': ['Inspector found efflorescence in basement', 'Stained drywall'],
         'disclosure_page': 3},
        {'description': 'No evidence attached'},
    ]}
    out = build_document_extracts(result)
    assert len(out['inspection_extracts']) == 2
    assert out['disclosure_extracts'] == [{
        'flag': 'Seller said no water intrusion',
        'evidence': 'Inspector found efflorescence in basement; Stained drywall',
        'source_page': 3,
    }]


def test_missing_or_none_sections_give_empty_extracts():
    from analysis_routes import build_document_extracts
    for result in ({}, {'risk_score': None, 'transparency_report': None},
                   {'risk_score': {'category_scores': None}}):
        assert build_document_extracts(result) == {
            'inspection_extracts': [], 'disclosure_extracts': []}


def test_artifacts_are_filtered():
    from analysis_routes import build_document_extracts
    out = build_document_extracts({'risk_score': {'category_scores': [
        # only the first 3 issues per category are considered
        {'category': 'x', 'key_issues': ['FINDINGS: None', 'N/A',
                                          'Water heater lacks seismic strapping']}]}})
    assert [e['finding'] for e in out['inspection_extracts']] == [
        'Water heater lacks seismic strapping']


def test_offer_letter_without_disclosure_does_not_crash():
    from negotiation_toolkit import NegotiationToolkit
    analysis = _inspection_only_result()
    analysis['risk_score']['category_scores'] = [
        c for c in analysis['risk_score']['category_scores'] if c]
    analysis.update({'cross_reference': None, 'offer_strategy': None,
                     'inspection_report': None, 'risk_dna': None})
    doc = NegotiationToolkit().generate_offer_justification_letter(
        analysis=analysis, property_address='1 Test St, Testville, CA 94000',
        asking_price=800000, recommended_offer=760000, buyer_name='Test Buyer')
    assert doc.content


def test_address_utils_has_no_invalid_escapes():
    src = open(os.path.join(HERE, 'address_utils.py'), encoding='utf-8').read()
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        compile(src, 'address_utils.py', 'exec')
