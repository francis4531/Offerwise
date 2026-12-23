"""unsubscribe_route.py — v5.89.353

The outreach subsystem is gone, but unsubscribe links in emails that were
already sent must keep working (CAN-SPAM requires honoring them for 30 days
after a send, and it is simply the right thing to do). This is the one piece of
outreach_campaign_service that survives: verify the HMAC token the old sender
put in the link and record the address in the outreach_unsubscribes table.
"""
import hashlib
import hmac
import os

from flask import request


def verify_unsubscribe_token(email, campaign_id, token):
    secret = os.environ.get('OUTREACH_UNSUB_SECRET') or os.environ.get('SECRET_KEY', 'fallback-key')
    payload = f'{(email or "").lower()}:{campaign_id or 0}'
    expected = hmac.new(secret.encode('utf-8'), payload.encode('utf-8'), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(expected, token or '')


def add_unsubscribe(email, reason='manual', campaign_id=None):
    from models import db, OutreachUnsubscribe
    email = (email or '').strip().lower()
    if not email:
        return None
    existing = OutreachUnsubscribe.query.filter(db.func.lower(OutreachUnsubscribe.email) == email).first()
    if existing:
        return existing
    row = OutreachUnsubscribe(email=email, reason=reason, campaign_id=campaign_id, notes='')
    db.session.add(row)
    db.session.commit()
    return row


_PAGE = '<html><body style="font-family:sans-serif;padding:40px;max-width:600px;margin:0 auto">{body}</body></html>'
_CONTACT = '<p>Please email francis@getofferwise.ai to be removed.</p>'


def register_unsubscribe_route(app):
    @app.route('/unsubscribe', methods=['GET', 'POST'])
    def public_unsubscribe():
        email = (request.args.get('e') or '').strip()
        token = (request.args.get('t') or '').strip()
        try:
            campaign_id = int(request.args.get('c') or 0)
        except (TypeError, ValueError):
            campaign_id = 0
        if not email or not token:
            return _PAGE.format(body='<h2>Invalid unsubscribe link</h2><p>The link is missing required parameters.</p>' + _CONTACT), 400
        if not verify_unsubscribe_token(email, campaign_id, token):
            return _PAGE.format(body='<h2>Invalid unsubscribe link</h2><p>This unsubscribe link could not be verified.</p>' + _CONTACT), 400
        add_unsubscribe(email, reason='manual', campaign_id=campaign_id or None)
        return _PAGE.format(body=f'<h2>Unsubscribed</h2><p>{email} has been removed from OfferWise emails. '
                                 'You will not receive further emails from us.</p>'), 200
    return public_unsubscribe
