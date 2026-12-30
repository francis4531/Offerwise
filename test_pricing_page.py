"""v5.89.366: pricing page redesign and checkout fix.

The old /pricing called Stripe() without ever loading Stripe.js, so every
buyer "Get Started" click threw and showed "Network error". The API now
returns Stripe's hosted checkout URL and the page redirects to it.
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))


def _read(rel):
    with open(os.path.join(HERE, rel), encoding="utf-8") as f:
        return f.read()


def test_checkout_api_returns_hosted_url():
    src = _read("app.py")
    body = src[src.index("def create_checkout_session"):]
    body = body[: body.index("\n@app.route")]
    returns = re.findall(r"return jsonify\(\{'sessionId'[^\n]*", body)
    assert returns, "no sessionId responses found"
    for r in returns:
        assert "'url'" in r, r


def test_pricing_page_redirects_to_url_and_needs_no_stripe_js():
    html = _read("static/pricing.html")
    assert "window.location.href = data.url" in html
    # Either Stripe.js is loaded, or Stripe() is never called bare.
    if "js.stripe.com" not in html:
        code = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", "", html)  # ignore comments
        assert not re.search(r"(?<![.\w])Stripe\(", code)


def test_pricing_page_sells_every_buyer_plan():
    html = _read("static/pricing.html")
    for plan in ("buyer_starter", "buyer_pro", "buyer_unlimited"):
        assert 'data-cta="%s"' % plan in html, plan


def test_subscribers_change_plans_in_billing_portal():
    html = _read("static/pricing.html")
    assert "/api/billing-portal" in html


def test_homepage_has_no_pricing_section():
    html = _read("static/index.html")
    assert 'id="pricing"' not in html
    assert 'href="#pricing"' not in html
    assert 'href="/pricing"' in html
