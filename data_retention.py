"""
Nightly data hygiene (v5.89.356).

Two jobs, both idempotent and safe to run more than once a day:

  expire_property_watches()  marks PropertyWatch rows inactive once expires_at
                             has passed. The monitors filter on is_active, so
                             without this sweep a 45-day watch kept generating
                             RentCast calls and alert emails forever.

  run_retention()            deletes rows and files nobody reads again:
                             expired or used magic links, expired share links,
                             tickets resolved for 90 days (and their messages),
                             GTM funnel and email events older than 90 days,
                             external API cache rows past their TTL, crawled/*
                             archive folders beyond the newest 7 per source,
                             and *.json training snapshots older than 365 days.

Every step is wrapped so one failure (missing table on an old DB, a locked
file) never stops the others. Both return a dict of counts for the log.
"""
import logging
import os
import shutil
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

RETENTION_DAYS = int(os.environ.get('RETENTION_DAYS', '90'))
SNAPSHOT_RETENTION_DAYS = int(os.environ.get('SNAPSHOT_RETENTION_DAYS', '365'))
CRAWLED_ARCHIVES_TO_KEEP = int(os.environ.get('CRAWLED_ARCHIVES_TO_KEEP', '7'))
EXTERNAL_CACHE_DAYS = int(os.environ.get('EXTERNAL_CACHE_DAYS', '60'))


def _docrepo_root():
    return os.environ.get('DOCREPO_PATH', '/var/data/docrepo')


def expire_property_watches(now=None):
    """Deactivate watches whose expires_at is in the past. Returns the count."""
    from models import db, PropertyWatch
    now = now or datetime.utcnow()
    try:
        n = (PropertyWatch.query
             .filter(PropertyWatch.is_active.is_(True),
                     PropertyWatch.expires_at.isnot(None),
                     PropertyWatch.expires_at < now)
             .update({PropertyWatch.is_active: False}, synchronize_session=False))
        db.session.commit()
        if n:
            logger.info("watch expiry: %d watch(es) deactivated", n)
        return int(n or 0)
    except Exception as e:
        db.session.rollback()
        logger.warning("watch expiry failed: %s", e)
        return 0


def _step(counts, name, fn):
    from models import db
    try:
        counts[name] = int(fn() or 0)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        counts[name] = -1
        logger.warning("retention step %s failed: %s", name, e)


def run_retention(now=None, days=None):
    """Delete stale rows and files. Returns {step: rows_or_files_removed}."""
    from models import db
    now = now or datetime.utcnow()
    days = days or RETENTION_DAYS
    cutoff = now - timedelta(days=days)
    counts = {}

    def magic_links():
        from models import MagicLink
        q = MagicLink.query.filter(MagicLink.expires_at < cutoff)
        return q.delete(synchronize_session=False)
    _step(counts, 'magic_links', magic_links)

    def share_links():
        from models import ShareLink
        q = ShareLink.query.filter(ShareLink.expires_at.isnot(None), ShareLink.expires_at < cutoff)
        return q.delete(synchronize_session=False)
    _step(counts, 'share_links', share_links)

    def tickets():
        from models import Ticket, TicketMessage
        old = Ticket.query.filter(Ticket.status.in_(('resolved', 'closed')),
                                  Ticket.resolved_at.isnot(None),
                                  Ticket.resolved_at < cutoff)
        ids = [t.id for t in old.with_entities(Ticket.id).all()]
        if not ids:
            return 0
        TicketMessage.query.filter(TicketMessage.ticket_id.in_(ids)).delete(synchronize_session=False)
        return Ticket.query.filter(Ticket.id.in_(ids)).delete(synchronize_session=False)
    _step(counts, 'tickets', tickets)

    def funnel_events():
        from models import GTMFunnelEvent
        return GTMFunnelEvent.query.filter(GTMFunnelEvent.created_at < cutoff).delete(synchronize_session=False)
    _step(counts, 'gtm_funnel_events', funnel_events)

    def email_events():
        from models import EmailEvent
        return EmailEvent.query.filter(EmailEvent.ts < cutoff).delete(synchronize_session=False)
    _step(counts, 'email_events', email_events)

    def api_cache():
        from models import ExternalApiCache
        c = now - timedelta(days=EXTERNAL_CACHE_DAYS)
        return ExternalApiCache.query.filter(ExternalApiCache.fetched_at < c).delete(synchronize_session=False)
    _step(counts, 'external_api_cache', api_cache)

    counts['crawled_archives'] = prune_crawled_archives()
    counts['ml_snapshots'] = prune_old_files(os.path.join(_docrepo_root(), 'ml_snapshots'),
                                             SNAPSHOT_RETENTION_DAYS, now=now)
    logger.info("retention: %s", counts)
    return counts


def prune_crawled_archives(keep=None, base=None):
    """Keep only the newest `keep` dated folders under crawled/<source>/."""
    keep = keep or CRAWLED_ARCHIVES_TO_KEEP
    base = base or os.path.join(_docrepo_root(), 'crawled')
    removed = 0
    if not os.path.isdir(base):
        return 0
    for source in os.listdir(base):
        sp = os.path.join(base, source)
        if not os.path.isdir(sp):
            continue
        dated = sorted(d for d in os.listdir(sp) if os.path.isdir(os.path.join(sp, d)))
        for d in dated[:-keep] if len(dated) > keep else []:
            try:
                shutil.rmtree(os.path.join(sp, d))
                removed += 1
            except Exception as e:
                logger.warning("could not remove %s/%s: %s", source, d, e)
    return removed


def prune_old_files(folder, max_age_days, now=None, suffixes=('.json', '.jsonl', '.csv')):
    """Delete files in `folder` (not recursive) older than max_age_days."""
    if not folder or not os.path.isdir(folder):
        return 0
    now = now or datetime.utcnow()
    cutoff_ts = (now - timedelta(days=max_age_days)).timestamp()
    removed = 0
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if not os.path.isfile(p) or not name.lower().endswith(suffixes):
            continue
        try:
            if os.path.getmtime(p) < cutoff_ts:
                os.remove(p)
                removed += 1
        except Exception as e:
            logger.warning("could not remove %s: %s", p, e)
    return removed


def nightly_maintenance():
    """Entry point for the scheduler: watch expiry then retention."""
    out = {'watches_expired': expire_property_watches()}
    out.update(run_retention())
    return out
