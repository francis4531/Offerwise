"""rentcast_cache.py — v5.89.356: one door to RentCast, with a shared cache and a monthly budget.

Before this, an analysis called RentCast four times for one address (the
fast path fetched /avm/value and /markets, then the research agent fetched the
same two again seconds later), the monitoring jobs called /avm/value per active
watch every day, and every caller had its own in-memory cache that died with
the worker. On the 50-call free tier the month was gone after a dozen analyses.

  rentcast_get(endpoint, params, timeout)  -> a Response-like object
     .status_code, .json(), .text, .from_cache

Cache: external_api_cache table, keyed by provider + endpoint + a normalized
key (address or zip plus the stable params), TTL 30 days (AVMs and market stats
do not move inside a month in any way that changes an offer). Budget: live
calls this calendar month are counted from the same table; past
RENTCAST_MONTHLY_CAP (default 45) only cached answers are served and the
caller gets a 429-shaped response it already knows how to degrade on.

Works without an app context (falls back to a small process cache) so the
research thread and tests never fail because of it.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

import requests

logger = logging.getLogger(__name__)

PROVIDER = 'rentcast'
BASE = 'https://api.rentcast.io/v1'
DEFAULT_TTL_DAYS = 30
_MEM = {}
_MEM_LOCK = threading.Lock()
_STABLE_PARAM_KEYS = ('address', 'zipCode', 'city', 'state', 'dataType', 'historyRange',
                      'compCount', 'maxRadius', 'daysOld', 'status', 'limit', 'radius',
                      'propertyType', 'latitude', 'longitude')


class CachedResponse:
    def __init__(self, status_code, payload, text='', from_cache=False):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else '')
        self.from_cache = from_cache
        self.ok = 200 <= status_code < 300

    def json(self):
        if self._payload is None:
            raise ValueError('no JSON body')
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f'{self.status_code} from cache')


def _norm_address(a):
    a = (a or '').lower().strip()
    a = re.sub(r'[.,#]', ' ', a)
    a = re.sub(r'\s+', ' ', a)
    for long, short in (('street', 'st'), ('avenue', 'ave'), ('road', 'rd'), ('drive', 'dr'),
                        ('lane', 'ln'), ('court', 'ct'), ('boulevard', 'blvd'), ('place', 'pl'),
                        ('terrace', 'ter'), ('circle', 'cir'), ('highway', 'hwy'), ('parkway', 'pkwy')):
        a = re.sub(rf'\b{long}\b', short, a)
    return a


def cache_key(endpoint, params):
    stable = {}
    for k in _STABLE_PARAM_KEYS:
        if k in (params or {}) and params[k] not in (None, ''):
            v = params[k]
            stable[k] = _norm_address(v) if k == 'address' else str(v)
    raw = endpoint.strip('/') + '|' + json.dumps(stable, sort_keys=True)
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


def monthly_cap():
    try:
        return int(os.environ.get('RENTCAST_MONTHLY_CAP', '45'))
    except ValueError:
        return 45


def _db():
    """Return (db, ExternalApiCache) when an app context is active, else (None, None)."""
    try:
        from flask import has_app_context
        if not has_app_context():
            return None, None
        from models import db, ExternalApiCache
        return db, ExternalApiCache
    except Exception:
        return None, None


def monthly_live_calls(db=None, model=None):
    if db is None:
        db, model = _db()
    if db is None:
        return 0
    try:
        start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return model.query.filter(model.provider == PROVIDER, model.live_call == True,  # noqa: E712
                                  model.fetched_at >= start).count()
    except Exception as e:
        logger.debug(f'rentcast_cache: count failed: {e}')
        return 0


def _read(db, model, endpoint, key, ttl_days):
    if db is None:
        with _MEM_LOCK:
            hit = _MEM.get((endpoint, key))
        if hit and time.time() - hit[0] < ttl_days * 86400:
            return hit[1], hit[2]
        return None
    try:
        row = (model.query.filter_by(provider=PROVIDER, endpoint=endpoint, cache_key=key)
               .order_by(model.fetched_at.desc()).first())
        if row and row.fetched_at and row.fetched_at >= datetime.utcnow() - timedelta(days=ttl_days):
            return row.status_code, json.loads(row.payload_json) if row.payload_json else None
    except Exception as e:
        logger.debug(f'rentcast_cache: read failed: {e}')
    return None


def _write(db, model, endpoint, key, status_code, payload, live_call):
    if db is None:
        with _MEM_LOCK:
            _MEM[(endpoint, key)] = (time.time(), status_code, payload)
        return
    try:
        db.session.add(model(provider=PROVIDER, endpoint=endpoint, cache_key=key, status_code=status_code,
                             payload_json=json.dumps(payload) if payload is not None else None,
                             live_call=bool(live_call), fetched_at=datetime.utcnow()))
        db.session.commit()
    except Exception as e:
        logger.debug(f'rentcast_cache: write failed: {e}')
        try:
            db.session.rollback()
        except Exception:
            pass


def rentcast_get(endpoint, params=None, timeout=10, ttl_days=DEFAULT_TTL_DAYS, api_key=None, headers=None):
    """GET a RentCast endpoint through the cache and budget."""
    endpoint = endpoint.replace(BASE, '').strip('/')
    key = cache_key(endpoint, params)
    db, model = _db()
    hit = _read(db, model, endpoint, key, ttl_days)
    if hit is not None:
        return CachedResponse(hit[0], hit[1], from_cache=True)

    api_key = api_key or os.environ.get('RENTCAST_API_KEY', '')
    if not api_key:
        return CachedResponse(401, {'error': 'RENTCAST_API_KEY not configured'})

    used = monthly_live_calls(db, model)
    if used >= monthly_cap():
        logger.warning(f'rentcast_cache: monthly cap reached ({used}/{monthly_cap()}); serving cache only')
        return CachedResponse(429, {'error': 'monthly RentCast budget reached', 'used': used, 'cap': monthly_cap()})

    h = {'X-Api-Key': api_key, 'Accept': 'application/json', 'User-Agent': 'OfferWise/1.0'}
    if headers:
        h.update(headers)
    resp = requests.get(f'{BASE}/{endpoint}', params=params, headers=h, timeout=timeout)
    payload = None
    try:
        payload = resp.json()
    except Exception:
        payload = None
    # Cache successes and definitive misses (404: address not in their database).
    if resp.status_code in (200, 404):
        _write(db, model, endpoint, key, resp.status_code, payload, live_call=True)
    else:
        # still count the live call against the budget
        _write(db, model, endpoint, key + ':err:' + str(int(time.time())), resp.status_code, None, live_call=True)
    return CachedResponse(resp.status_code, payload, text=resp.text, from_cache=False)
