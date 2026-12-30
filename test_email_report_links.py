"""v5.89.365: email links that reopen a report.

OfferWatch alerts link with the *analysis* id; the analysis-complete email
links with the *property* id. app.html used to match every ?analysis= value
against property_id, so alert links opened the wrong report (or none). The
reopened result also lacked property_price, so the Price tab ("The math",
market) rendered nothing.
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


def test_alert_links_use_analysis_id_param():
    src = _read("agentic_monitor.py")
    # Every link built from watch.analysis_id must use the explicit param.
    assert "app?analysis={watch.analysis_id}" not in src
    assert src.count("app?analysis_id={watch.analysis_id}") >= 1


def test_analysis_email_links_use_property_id():
    src = _read("email_service.py")
    for m in re.finditer(r"app\?analysis=[^\"'&]*", src):
        window = src[m.start() - 200 : m.end() + 40]
        assert "property_id" in window, window


def test_app_loader_matches_by_analysis_id_for_alerts():
    html = _read("static/app.html")
    assert "urlParams.get('analysis_id')" in html
    # Legacy alert links (?analysis=<analysis id> + an alert utm_source) are
    # matched by analysis id; only the analysis-complete email uses property id.
    assert "utmSource !== 'analysis_email'" in html
    assert "String(a.analysis_id ?? a.id) === String(analysisParam)" in html


def test_app_loader_injects_asking_price():
    html = _read("static/app.html")
    assert "property_price: match.full_result.property_price || match.asking_price" in html


def test_user_analyses_api_returns_asking_price_and_ids():
    src = _read("user_routes.py")
    for key in ("'analysis_id':", "'property_id':", "'asking_price':", "'full_result':"):
        assert key in src, key
