# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash pings of Firefox desktop, read through STMO (Redash).

Firefox sends a crash ping for every crash, whether or not the user submits
the crash report Socorro counts.  Mozilla's ingest
(https://github.com/mozilla/crash-ping-ingest) symbolicates a sample of
them every day and gives each one a Socorro signature: one major version
per channel (release N, beta N+1, nightly N+2), per OS, process type and
utility actor, every ping on nightly and beta, 5000 per stratum on
release.  Weighting each sampled ping by its stratum's population over its
sample size estimates the day's crash pings per signature; a utility ping
with several stratified actors is in one stratum per actor and its weight
is divided by that count (the same estimator as crash-clouseau's
``crashpings.py``).

The scheduler reads one chunk of days per run (``maybe_refresh``); the web
process only reads the tables.  Needs ``REDASH_API_KEY``; without it
nothing is fetched and the page shows what is stored.
"""

import argparse
import datetime
import json
import os
import re
import time

import requests
import sqlalchemy as sa

from spikes import db
from spikes.logger import logger
from . import config, models, versions


FEED = 'crash-pings'
USER_AGENT = 'crash-spikes dashboard (+https://github.com/mozilla/spikes)'
DESKTOP_OS = ('Windows', 'Mac', 'Linux')
POLL_SECONDS = 2
DEFAULTS = {
    'products': ['Firefox'],
    'channels': ['nightly', 'beta', 'release'],
    'url': 'https://sql.telemetry.mozilla.org',
    'data_source_id': 63,
    # days per query (one query per run)
    'chunk_days': 7,
    # signatures kept per channel and day, the largest estimates first
    'top_signatures': 1000,
    # a run waits that long for STMO; a longer query keeps running there
    # and the next run picks its result up from Redash's cache
    'timeout_seconds': 45,
    # a day the ingest has not processed yet is asked for again after...
    'retry_minutes': 60,
    # ... until it is that many days old (then given up: no data)
    'give_up_days': 4,
    'failure_retry_minutes': 15,
}


def settings():
    """The ``crash_pings`` config over the defaults, with the key and
    ``enabled`` (False without ``REDASH_API_KEY`` or with
    ``CRASH_PINGS_ENABLED=0``)."""
    cfg = dict(DEFAULTS)
    cfg.update(config.get('crash_pings') or {})
    key = os.getenv('REDASH_API_KEY', '').strip()
    switch = os.getenv('CRASH_PINGS_ENABLED', '1').strip().lower()
    cfg['key'] = key
    cfg['url'] = os.getenv('REDASH_URL') or cfg['url']
    cfg['enabled'] = bool(key) and switch not in ('0', 'false', 'no', 'off')
    return cfg


def pairs(cfg=None):
    """(product, real channel) pairs that have crash pings."""
    cfg = cfg or settings()
    return [(p, c) for p in config.products() if p in cfg['products']
            for c in config.channels(p) if c in cfg['channels']]


def supported(product, channel_key):
    real, _ = config.split_channel(channel_key)
    return (product, real) in pairs()


def retention_days():
    return int(config.get('history_days', 180))


# --------------------------------------------------------------------------
# STMO
# --------------------------------------------------------------------------

class QueryError(Exception):
    pass


class QueryTimeout(QueryError):
    pass


def _literal(text):
    """A channel name as a BigQuery string (they come from the config)."""
    if not re.fullmatch(r'[a-z]+', str(text)):
        raise ValueError('unexpected channel name: {!r}'.format(text))
    return "'{}'".format(text)


def query(sql, cfg, max_age, timeout=None):
    """Rows of an STMO query.

    Raises QueryTimeout when the result is not there within the deadline
    (the job keeps running on STMO: the same query text gets its result
    from the cache later) and QueryError when it failed."""
    base = cfg['url'].rstrip('/')
    timeout = timeout or cfg['timeout_seconds']
    deadline = time.monotonic() + timeout

    def left(cap):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QueryTimeout('no result within {}s'.format(timeout))
        return min(cap, remaining)

    def call(method, path, cap, **kwargs):
        try:
            r = session.request(method, base + path, timeout=left(cap),
                                **kwargs)
        except requests.Timeout as ex:
            raise QueryTimeout(str(ex)) from ex
        except requests.RequestException as ex:
            raise QueryError(str(ex)) from ex
        if r.status_code >= 400:
            raise QueryError('HTTP {} on {}'.format(r.status_code, path))
        return r.json()

    with requests.Session() as session:
        session.headers.update({'Authorization': 'Key ' + cfg['key'],
                                'User-Agent': USER_AGENT})
        body = call('POST', '/api/query_results', 30, json={
            'data_source_id': cfg['data_source_id'], 'query': sql,
            'parameters': {}, 'max_age': int(max_age)})
        result = body.get('query_result')
        job = body.get('job') or {}
        while result is None:
            status = job.get('status')
            if status == 3:
                result = call('GET', '/api/query_results/{}'.format(
                    job['query_result_id']), 60)['query_result']
                break
            if status in (4, 5) or not job.get('id'):
                raise QueryError('query failed: {}'.format(
                    str(job.get('error'))[:200]))
            time.sleep(left(POLL_SECONDS))
            job = call('GET', '/api/jobs/{}'.format(job['id']),
                       30).get('job') or {}
    data = result.get('data') or {}
    rows = data.get('rows') or []
    logger.info('Dashboard: crash pings, %d rows, %s bytes scanned',
                len(rows), (data.get('metadata') or {}).get('data_scanned'))
    return rows


def sql_for(start, end, channels, top):
    """Per (channel, day): the total over every stratum (signature ``''``,
    with the sampled major) and the *top* signatures by estimate.

    ``rw`` is the stratum's weight (population / sample size), ``m`` the
    number of stratified utility actors a ping carries (it was sampled in
    that many strata); ``w = rw / m`` keeps the sum unbiased.  A count is
    exact when every weight is 1 (the whole stratum was processed)."""
    return """WITH
cfg AS (
  SELECT id, date, channel, version, count AS total, utility_actor
  FROM `moz-fx-data-shared-prod.crash_ping_ingest_external.ingest_config`
  WHERE channel IN ({channels}) AND os IN ({os})
    AND date BETWEEN '{start}' AND '{end}'),
actors_by_day AS (
  SELECT date, ARRAY_AGG(DISTINCT utility_actor) AS actors
  FROM cfg WHERE utility_actor IS NOT NULL GROUP BY date),
io AS (
  SELECT document_id, signature, config_id,
    DATE(submission_timestamp) AS date
  FROM `moz-fx-data-shared-prod.crash_ping_ingest_external.ingest_output`
  WHERE DATE(submission_timestamp) BETWEEN '{start}' AND '{end}'),
k AS (SELECT config_id, date, COUNT(*) AS sampled FROM io GROUP BY 1, 2),
p AS (
  SELECT document_id, client_info.client_id AS cid,
    metrics.string_list.crash_utility_actors_name AS actors
  FROM `moz-fx-data-shared-prod.telemetry.firefox_crashes`
  WHERE DATE(submission_timestamp) BETWEEN '{start}' AND '{end}'
    AND normalized_app_id IS NULL),
weighted AS (
  SELECT io.document_id AS doc, io.signature, io.date, cfg.channel,
    cfg.version, p.cid, cfg.total / k.sampled AS rw,
    IF(cfg.utility_actor IS NULL, 1, GREATEST(1, (
      SELECT COUNT(DISTINCT actor)
      FROM UNNEST(p.actors) AS actor
      WHERE actor IN UNNEST(actors_by_day.actors)
    ))) AS m
  FROM io
  JOIN cfg ON cfg.id = io.config_id AND cfg.date = io.date
  JOIN k ON k.config_id = io.config_id AND k.date = io.date
  LEFT JOIN p USING (document_id)
  LEFT JOIN actors_by_day ON actors_by_day.date = io.date),
s AS (SELECT *, rw / m AS w FROM weighted),
totals AS (
  SELECT channel, date, SUM(w) AS est, COUNT(DISTINCT doc) AS sampled,
    COUNT(DISTINCT cid) AS clients, MAX(rw) AS max_weight,
    MAX(version) AS major
  FROM s GROUP BY 1, 2),
by_signature AS (
  SELECT channel, date, signature, SUM(w) AS est,
    COUNT(DISTINCT doc) AS sampled, COUNT(DISTINCT cid) AS clients,
    MAX(rw) AS max_weight
  FROM s WHERE signature IS NOT NULL AND signature != ''
  GROUP BY 1, 2, 3),
ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY channel, date
                               ORDER BY est DESC, signature) AS rnk
  FROM by_signature)
SELECT channel, CAST(date AS STRING) AS day, '' AS signature, est, sampled,
  clients, max_weight, major
FROM totals
UNION ALL
SELECT channel, CAST(date AS STRING) AS day, signature, est, sampled,
  clients, max_weight, NULL AS major
FROM ranked WHERE rnk <= {top}""".format(
        channels=', '.join(_literal(c) for c in channels),
        os=', '.join("'{}'".format(o) for o in DESKTOP_OS),
        start=start.isoformat(), end=end.isoformat(), top=int(top))


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------

def _days(start, end):
    return [start + datetime.timedelta(days=i)
            for i in range((end - start).days + 1)]


def due_days(today, now, cfg):
    """Days (oldest of the retention to yesterday) still to read: never
    read, or not processed by the ingest yet and last asked for more than
    ``retry_minutes`` ago."""
    start = today - datetime.timedelta(days=retention_days())
    yesterday = today - datetime.timedelta(days=1)
    retry = datetime.timedelta(minutes=cfg['retry_minutes'])
    due = set()
    days = _days(start, yesterday)
    for product, channel in pairs(cfg):
        known = models.load_ping_days(product, channel, start, yesterday)
        for day in days:
            row = known.get(day)
            if row is None or (not row.complete and
                               now - row.checked_at >= retry):
                due.add(day)
    return sorted(due)


def last_failure(now, cfg):
    """True during backoff after a recorded failure."""
    row = db.session.get(models.Feed, FEED)
    return row is not None and not row.ok and \
        now - row.fetched_at < datetime.timedelta(
            minutes=cfg['failure_retry_minutes'])


def plan(today, now, cfg):
    """``(start, end)`` of the next query: the chunk ending at the newest
    due day (recent days matter most; the backfill walks back), or None."""
    due = due_days(today, now, cfg)
    if not due:
        return None
    end = due[-1]
    start = max(due[0], end - datetime.timedelta(days=cfg['chunk_days'] - 1))
    return start, end


def parse(rows):
    """``{(channel, day): {'total': row, 'signatures': {sig: row}}}``."""
    out = {}
    for r in rows:
        try:
            day = datetime.date.fromisoformat(str(r.get('day'))[:10])
        except ValueError:
            continue
        entry = out.setdefault((r.get('channel'), day),
                               {'total': None, 'signatures': {}})
        values = {'crashes': float(r.get('est') or 0),
                  'sampled': int(r.get('sampled') or 0),
                  'clients': int(r.get('clients') or 0),
                  'exact': float(r.get('max_weight') or 0) <= 1.0}
        if r.get('signature'):
            entry['signatures'][r['signature']] = values
        else:
            values['major'] = int(r['major']) if r.get('major') is not None \
                else None
            entry['total'] = values
    return out


def write(parsed, start, end, today, now, cfg):
    """Store a chunk.  A (channel, day) without a total has not been
    processed by the ingest: asked for again later, given up on after
    ``give_up_days`` (an already stored day is never erased).  Returns the
    number of (channel, day) stored with data."""
    give_up = today - datetime.timedelta(days=cfg['give_up_days'])
    top = int(cfg['top_signatures'])
    days = _days(start, end)
    stored = 0
    for product, channel in pairs(cfg):
        known = models.load_ping_days(product, channel, start, end)
        processed = {}
        totals = []
        for day in days:
            entry = parsed.get((channel, day))
            key = dict(product=product, channel=channel, day=day,
                       checked_at=now)
            if entry is None or entry['total'] is None:
                row = known.get(day)
                if row is None or row.crashes is None:
                    totals.append(dict(key, complete=day < give_up))
                continue
            sigs = entry['signatures']
            cutoff = min((v['crashes'] for v in sigs.values()), default=0.0) \
                if len(sigs) >= top else 0.0
            totals.append(dict(entry['total'], **key, cutoff=cutoff,
                               complete=True))
            processed[day] = sigs
        models.upsert(models.PingDay, totals, ['product', 'channel', 'day'])
        if processed:
            # PostgreSQL rejects NUL in text. Preserve the cutoff by
            # filtering only the lookup.
            names = {sig for sigs in processed.values() for sig in sigs
                     if '\x00' not in sig}
            ids = models.series_ids(product, channel, names, create=False)
            models.delete_ping_daily(product, channel, processed)
            models.upsert(models.PingDaily, [
                dict(v, series_id=ids[sig], day=day)
                for day, sigs in processed.items()
                for sig, v in sigs.items() if sig in ids],
                ['series_id', 'day'])
            stored += len(processed)
    return stored


def maybe_refresh(now, timeout=None):
    """One query when a day is due.  Returns what was done (for the run
    message), or None when nothing was asked."""
    cfg = settings()
    if not cfg['enabled'] or not pairs(cfg) or last_failure(now, cfg):
        return None
    today = now.date()
    chunk = plan(today, now, cfg)
    if chunk is None:
        return None
    start, end = chunk
    recent = end >= today - datetime.timedelta(days=cfg['give_up_days'])
    # a past day's result does not change: any cached one is good; a
    # recent one may still be missing the ingest's latest day
    max_age = cfg['retry_minutes'] * 30 if recent else 7 * 86400
    sql = sql_for(start, end, sorted({c for _, c in pairs(cfg)}),
                  cfg['top_signatures'])
    info = {'start': start.isoformat(), 'end': end.isoformat()}
    try:
        rows = query(sql, cfg, max_age, timeout=timeout)
        row_count = len(rows)
        days = write(parse(rows), start, end, today, now, cfg)
        models.save_feed(FEED, now, True, row_count)
        prune(today)
        db.session.commit()
    except QueryTimeout as ex:
        # still running on STMO: the next run gets it from the cache
        info['pending'] = str(ex)
        return info
    except Exception as ex:
        db.session.rollback()
        log = (logger.warning if isinstance(ex, QueryError)
               else logger.exception)
        log('Dashboard: crash ping refresh failed: %s', ex)
        error = str(ex)[:500]
        models.save_feed(FEED, now, False, 0, error or None)
        db.session.commit()
        info['error'] = error
        return info
    info['days'] = days
    info['rows'] = row_count
    return info


def prune(today):
    models.prune_pings(today - datetime.timedelta(days=retention_days()))


# --------------------------------------------------------------------------
# Reading (API)
# --------------------------------------------------------------------------

MAX_SWITCH_LAG_DAYS = 13  # a later change is not that release's switch


def switch_lag(switches, starts):
    """Median days from a release to the ingest's switch of major: the
    switch follows the release calendar by a day or two."""
    lags = []
    for day in switches:
        before = [s for s in starts if s <= day]
        if before and (day - max(before)).days <= MAX_SWITCH_LAG_DAYS:
            lags.append((day - max(before)).days)
    lags.sort()
    return lags[len(lags) // 2] if lags else 0


def cycles(product, channel_key, today):
    """The ingest's version cycles of a channel (:class:`versions.Cycles`):
    one per sampled major, from the day the ingest moved to it.  Every
    channel moves on the same day, a day or two after the release
    (release N, beta N+1, nightly N+2): neither the merge calendar of
    nightly nor the first betas tell when.  The next switches are the
    release calendar's next starts plus the median lag seen so far; the
    first cycle stored starts at the release before it."""
    real, _ = config.split_channel(channel_key)
    days = models.load_ping_days(
        product, real, today - datetime.timedelta(days=retention_days()))
    switches = []  # (day, major)
    for day in sorted(days):
        major = days[day].major
        if major and (not switches or switches[-1][1] != major):
            switches.append((day, major))
    release = versions.cycles_for(
        product, config.channel_key('release', config.SCOPE_CURRENT))
    starts = sorted(r.start for r in release.rows) if release else []
    lag = datetime.timedelta(days=switch_lag([d for d, _ in switches[1:]],
                                             starts))
    if switches:
        first = [s + lag for s in starts if s + lag <= switches[0][0]]
        if first:
            switches[0] = (max(first), switches[0][1])
        last = switches[-1][0]
        switches += [(s + lag, None) for s in starts if s + lag > last]
    rows = [versions.CycleData(day, switches[i + 1][0]
                               if i + 1 < len(switches) else None,
                               str(major) if major else None, {})
            for i, (day, major) in enumerate(switches)]
    return versions.Cycles(rows)


def latest_day(product, channel_key, today):
    """The latest day with crash pings (a :class:`models.PingDay`), or
    None."""
    real, _ = config.split_channel(channel_key)
    q = sa.select(models.PingDay).where(
        models.PingDay.product == product, models.PingDay.channel == real,
        models.PingDay.crashes.is_not(None),
        models.PingDay.day < today).order_by(
        models.PingDay.day.desc()).limit(1)
    return db.session.execute(q).scalar_one_or_none()


def available(today):
    """Whether any crash ping is stored for a recent day (the page shows
    its toggle then)."""
    since = today - datetime.timedelta(days=retention_days())
    q = sa.select(models.PingDay.day).where(
        models.PingDay.crashes.is_not(None),
        models.PingDay.day >= since).limit(1)
    return db.session.execute(q).first() is not None


def main(argv=None):
    """Print the SQL of a chunk, or run it and print a summary."""
    parser = argparse.ArgumentParser(description='Read crash pings (STMO)')
    parser.add_argument('--day', type=datetime.date.fromisoformat,
                        default=models.utctoday() - datetime.timedelta(
                            days=1))
    parser.add_argument('--days', type=int, default=1)
    parser.add_argument('--sql', action='store_true',
                        help='print the query instead of running it')
    args = parser.parse_args(argv)
    cfg = settings()
    start = args.day - datetime.timedelta(days=args.days - 1)
    sql = sql_for(start, args.day, cfg['channels'], cfg['top_signatures'])
    if args.sql:
        print(sql)
        return
    if not cfg['enabled']:
        raise SystemExit('REDASH_API_KEY is not set')
    rows = query(sql, cfg, 3600, timeout=600)
    out = {}
    for (channel, day), e in sorted(parse(rows).items(),
                                    key=lambda kv: (kv[0][1], kv[0][0])):
        top = sorted(e['signatures'].items(), key=lambda kv: -kv[1]['crashes'])
        out['{} {}'.format(day, channel)] = {
            'total': e['total'], 'signatures': len(e['signatures']),
            'top': top[:5]}
    print(json.dumps(out, indent=1, default=str))


if __name__ == '__main__':
    main()
