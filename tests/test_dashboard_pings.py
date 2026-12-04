# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Crash pings: the STMO query, the scheduler step and the API blocks,
with canned query results; no network."""

import datetime
import json
import os
import unittest
from unittest import mock

from spikes import app, db
from spikes.dashboard import api, config, models, pings, scoring, versions
from tests.test_dashboard_pipeline import DBTestCase, seed_channel


NOW = datetime.datetime(2026, 9, 2, 12, 0, 0)
TODAY = NOW.date()
KEY = {'REDASH_API_KEY': 'test-key'}


def day(n):
    """*n* days before today."""
    return TODAY - datetime.timedelta(days=n)


YESTERDAY = day(1)


def ping(channel, date, est, *, signature='', major=150, sampled=None,
         clients=None, max_weight=1.0):
    return {'channel': channel, 'day': date.isoformat(),
            'signature': signature, 'est': est,
            'sampled': int(est) if sampled is None else sampled,
            'clients': int(est) // 2 if clients is None else clients,
            'max_weight': max_weight, 'major': None if signature else major}


class QueryTextTest(unittest.TestCase):

    def test_sql(self):
        sql = pings.sql_for(day(7), day(1), ['beta', 'release'], 1000)
        self.assertIn("date BETWEEN '2026-08-26' AND '2026-09-01'", sql)
        self.assertIn("channel IN ('beta', 'release')", sql)
        self.assertIn("os IN ('Windows', 'Mac', 'Linux')", sql)
        self.assertIn('rnk <= 1000', sql)
        self.assertIn('normalized_app_id IS NULL', sql)
        with self.assertRaises(ValueError):
            pings.sql_for(day(1), day(1), ["release' OR 1=1 --"], 10)

    def test_parse(self):
        parsed = pings.parse([
            ping('release', day(1), 1234.5, major=150, max_weight=3.2),
            ping('release', day(1), 600.0, signature='A', sampled=200,
                 max_weight=3.2),
            ping('release', day(1), 12.0, signature='B'),
            {'channel': 'release', 'day': 'garbage'},
        ])
        entry = parsed[('release', day(1))]
        self.assertEqual(entry['total'], {
            'crashes': 1234.5, 'sampled': 1234, 'clients': 617,
            'exact': False, 'major': 150})
        self.assertEqual(entry['signatures']['A']['sampled'], 200)
        self.assertFalse(entry['signatures']['A']['exact'])
        self.assertTrue(entry['signatures']['B']['exact'])
        self.assertEqual(len(parsed), 1)

    def test_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pings.settings()['enabled'])
        with mock.patch.dict(os.environ, KEY, clear=True):
            self.assertTrue(pings.settings()['enabled'])
        with mock.patch.dict(os.environ, dict(KEY, CRASH_PINGS_ENABLED='0'),
                             clear=True):
            self.assertFalse(pings.settings()['enabled'])
        self.assertEqual(pings.pairs(pings.settings()), [
            ('Firefox', 'nightly'), ('Firefox', 'beta'),
            ('Firefox', 'release')])
        self.assertTrue(pings.supported('Firefox', 'release@current'))
        self.assertFalse(pings.supported('Firefox', 'esr'))
        self.assertFalse(pings.supported('Fenix', 'release'))


class FakeQuery:
    """Serve rows per (start, end) and record the asked ranges."""

    def __init__(self, rows=(), error=None):
        self.rows = list(rows)
        self.error = error
        self.calls = []

    def __call__(self, sql, cfg, max_age, timeout=None):
        self.calls.append((sql, max_age))
        if self.error is not None:
            raise self.error
        bounds = sql.partition('date BETWEEN ')[2].split("'", 4)
        start, end = bounds[1], bounds[3]
        return [r for r in self.rows if start <= r['day'] <= end]


class RefreshTest(DBTestCase):

    def setUp(self):
        super().setUp()
        previous = config.override(
            history_days=10, products=['Firefox'],
            channels={'Firefox': ['beta', 'release']},
            crash_pings={'chunk_days': 7, 'top_signatures': 3,
                         'give_up_days': 4})
        self.addCleanup(config.restore, previous)
        self.ids = models.series_ids('Firefox', 'release',
                                     ['A', 'B', 'C', 'D'])
        models.series_ids('Firefox', 'release@current', ['A'])
        db.session.commit()
        env = mock.patch.dict(os.environ, KEY)
        env.start()
        self.addCleanup(env.stop)

    def refresh(self, fake, now=NOW):
        with mock.patch.object(pings, 'query', fake):
            return pings.maybe_refresh(now)

    def assert_refresh_backs_off(self, info, error):
        self.assertEqual(info['error'], error)
        self.assertNotIn('days', info)
        self.assertFalse(db.session.get(models.Feed, pings.FEED).ok)
        fake = FakeQuery()
        self.assertIsNone(self.refresh(fake,
                                       NOW + datetime.timedelta(minutes=5)))
        self.assertEqual(fake.calls, [])

    def test_disabled_without_key(self):
        fake = FakeQuery()
        with mock.patch.dict(os.environ, {'REDASH_API_KEY': ''}):
            self.assertIsNone(self.refresh(fake))
        self.assertEqual(fake.calls, [])

    def test_newest_chunk_first_then_backfill(self):
        rows = []
        for n in range(2, 11):  # yesterday is not processed yet
            for channel in ('beta', 'release'):
                rows.append(ping(channel, day(n), 1000.0 + n))
            rows += [ping('release', day(n), 500.0, signature='A', sampled=100,
                         clients=80, max_weight=5.0),
                     ping('release', day(n), 50.0, signature='B'),
                     ping('release', day(n), 20.0, signature='unknown')]
        fake = FakeQuery(rows)
        info = self.refresh(fake)
        self.assertEqual((info['start'], info['end']),
                         (day(7).isoformat(), day(1).isoformat()))
        # 6 processed days x 2 channels
        self.assertEqual(info['days'], 12)
        # a recent result may be cached for half the retry delay only
        self.assertEqual(fake.calls[0][1], 30 * 60)
        stored = models.load_ping_days('Firefox', 'release', day(10))
        self.assertIsNone(stored[YESTERDAY].crashes)
        self.assertFalse(stored[YESTERDAY].complete)
        self.assertEqual(stored[day(2)].crashes, 1002.0)
        self.assertEqual(stored[day(2)].major, 150)
        self.assertTrue(stored[day(2)].complete)
        # three signatures kept (the top): smaller ones are below 20
        self.assertEqual(stored[day(2)].cutoff, 20.0)
        daily = models.load_ping_daily(self.ids.values(), day(10))
        self.assertEqual(set(daily), {self.ids['A'], self.ids['B']})
        a = daily[self.ids['A']][day(2)]
        self.assertEqual((a.crashes, a.sampled, a.clients, a.exact),
                         (500.0, 100, 80, False))
        self.assertTrue(daily[self.ids['B']][day(2)].exact)

        # next run: the older days; yesterday is not due before an hour
        info = self.refresh(fake, NOW + datetime.timedelta(minutes=5))
        self.assertEqual((info['start'], info['end']),
                         (day(10).isoformat(), day(8).isoformat()))
        self.assertEqual(fake.calls[-1][1], 7 * 86400)
        self.assertIsNone(self.refresh(fake,
                                       NOW + datetime.timedelta(minutes=10)))
        # an hour later yesterday is asked for again, alone
        later = NOW + datetime.timedelta(minutes=61)
        fake.rows.append(ping('release', YESTERDAY, 900.0, major=151))
        fake.rows.append(ping('beta', YESTERDAY, 300.0, major=152))
        fake.rows.append(ping('release', YESTERDAY, 30.0, signature='A'))
        info = self.refresh(fake, later)
        self.assertEqual((info['start'], info['end']),
                         (YESTERDAY.isoformat(), YESTERDAY.isoformat()))
        stored = models.load_ping_days('Firefox', 'release', YESTERDAY)
        self.assertEqual(stored[YESTERDAY].major, 151)
        self.assertEqual(stored[YESTERDAY].cutoff, 0.0)  # nothing was cut
        self.assertIsNone(self.refresh(fake, later))

    def test_old_days_without_data_are_given_up(self):
        fake = FakeQuery([ping('release', day(2), 10.0),
                          ping('beta', day(2), 10.0)])
        self.refresh(fake)
        stored = models.load_ping_days('Firefox', 'release', day(10))
        # within give_up_days: asked for again later
        self.assertFalse(stored[day(3)].complete)
        # older: the ingest has nothing and never will
        self.assertTrue(stored[day(5)].complete)
        self.assertIsNone(stored[day(5)].crashes)

    def test_only_processed_days_are_replaced(self):
        cfg = pings.settings()
        start, end = day(2), day(1)
        initial = [ping('release', d, 10.0) for d in (start, end)]
        initial += [ping('release', d, 5.0, signature='A')
                    for d in (start, end)]
        pings.write(pings.parse(initial), start, end, TODAY, NOW, cfg)

        updated = pings.parse([ping('release', end, 20.0)])
        pings.write(updated, start, end, TODAY, NOW, cfg)

        stored = models.load_ping_days('Firefox', 'release', start, end)
        self.assertEqual({d: r.crashes for d, r in stored.items()},
                         {start: 10.0, end: 20.0})
        daily = models.load_ping_daily([self.ids['A']], start, end)
        self.assertEqual(list(daily[self.ids['A']]), [start])

    def test_timeout_can_be_retried_on_the_next_run(self):
        info = self.refresh(FakeQuery(error=pings.QueryTimeout('slow')))
        self.assertEqual(info['pending'], 'slow')
        self.assertEqual(models.load_ping_days('Firefox', 'release',
                                               day(10)), {})
        self.assertIsNotNone(self.refresh(
            FakeQuery(), NOW + datetime.timedelta(minutes=5)))

    def test_query_failure_backs_off(self):
        info = self.refresh(FakeQuery(error=pings.QueryError('HTTP 500')))
        self.assert_refresh_backs_off(info, 'HTTP 500')

    def test_nul_in_a_signature(self):
        invalid = 'bad\x00sig'
        rows = [
            ping('release', YESTERDAY, 100.0),
            ping('release', YESTERDAY, 7.0, signature='A'),
            ping('release', YESTERDAY, 6.0, signature='unknown'),
            ping('release', YESTERDAY, 5.0, signature=invalid),
        ]
        with mock.patch.object(models, 'series_ids',
                               wraps=models.series_ids) as lookup:
            self.refresh(FakeQuery(rows))
        searched = {sig for call in lookup.call_args_list
                    for sig in call.args[2]}
        self.assertNotIn(invalid, searched)
        daily = models.load_ping_daily([self.ids['A']], YESTERDAY)
        self.assertEqual(daily[self.ids['A']][YESTERDAY].crashes, 7.0)
        totals = models.load_ping_days('Firefox', 'release', YESTERDAY)
        self.assertEqual(totals[YESTERDAY].cutoff, 5.0)

    def test_storing_failure_backs_off(self):
        with mock.patch.object(pings, 'write',
                               side_effect=RuntimeError('bad row')):
            info = self.refresh(FakeQuery())
        self.assert_refresh_backs_off(info, 'bad row')

    def test_commit_failure_backs_off(self):
        fake = FakeQuery([ping('release', YESTERDAY, 100.0)])
        with mock.patch.object(
                db.session, 'commit', wraps=db.session.commit,
                side_effect=[RuntimeError('connection lost'), mock.DEFAULT]):
            info = self.refresh(fake)
        self.assert_refresh_backs_off(info, 'connection lost')
        self.assertEqual(models.load_ping_days('Firefox', 'release',
                                               day(10)), {})
        delay = pings.settings()['failure_retry_minutes']
        info = self.refresh(fake, NOW + datetime.timedelta(minutes=delay))
        self.assertEqual(info['days'], 1)
        totals = models.load_ping_days('Firefox', 'release', YESTERDAY)
        self.assertEqual(totals[YESTERDAY].crashes, 100.0)

    def test_prune_keeps_totals(self):
        date = day(2)
        data = pings.parse([ping('release', date, 10.0),
                            ping('release', date, 5.0, signature='A')])
        cfg = pings.settings()
        pings.write(data, date, date, TODAY, NOW, cfg)
        models.prune_pings(TODAY)
        self.assertEqual(models.load_ping_daily(self.ids.values(), day(10)),
                         {})
        self.assertEqual(models.load_ping_days('Firefox', 'release',
                                               date)[date].crashes, 10.0)
        # an orphan series goes with its ping rows
        pings.write(data, date, date, TODAY, NOW, cfg)
        models.prune(TODAY, 120, 3, 365, 10, 60, 30, 30)
        self.assertIsNone(models.get_series('Firefox', 'release', 'A'))
        self.assertEqual(models.load_ping_daily(self.ids.values(), date), {})


class CyclesTest(DBTestCase):

    def test_switch_lag(self):
        starts = [day(30), day(16), day(2)]
        self.assertEqual(pings.switch_lag([day(28), day(14)], starts), 2)
        # no release before, or too long after one: not a switch
        self.assertEqual(pings.switch_lag([day(40)], starts), 0)
        self.assertEqual(pings.switch_lag([day(2)], [day(20)]), 0)

    def test_cycles_follow_the_ingest(self):
        # releases 30 and 16 days ago, the next one in 12 days; the
        # ingest moves two days after each
        releases = versions.Cycles([
            versions.CycleData(day(30), day(16), '150', {}),
            versions.CycleData(day(16), TODAY + datetime.timedelta(days=12),
                               '151', {}),
            versions.CycleData(TODAY + datetime.timedelta(days=12), None,
                               '152', {})])
        rows = [ping('nightly', day(n), 100.0,
                     major=152 if n > 14 else 153) for n in range(1, 25)]
        previous = config.override(channels={'Firefox': ['nightly']})
        self.addCleanup(config.restore, previous)
        pings.write(pings.parse(rows), day(24), day(1), TODAY, NOW,
                    pings.settings())
        with mock.patch.object(versions, 'cycles_for',
                               return_value=releases):
            c = pings.cycles('Firefox', 'nightly@current', TODAY)
        self.assertEqual([(r.start, r.end, r.label) for r in c.rows], [
            (day(28), day(14), '152'),  # starts at the release before it
            (day(14), TODAY + datetime.timedelta(days=14), '153'),
            (TODAY + datetime.timedelta(days=14), None, None)])
        self.assertEqual(list(c.phase([day(14), TODAY])), [0, 14])


class ApiPingsTest(DBTestCase):

    def setUp(self):
        super().setUp()
        previous = config.override(products=['Firefox'],
                                   channels={'Firefox': ['release']},
                                   scopes=['all'])
        self.addCleanup(config.restore, previous)
        self.ids = seed_channel('Firefox', 'release', TODAY, NOW)
        scoring.score_channel('Firefox', 'release', TODAY, NOW)
        rows = []
        for n in range(1, 15):
            rows.append(ping('release', day(n), 50000.0 + n, major=150,
                              max_weight=4.0))
            rows.append(ping('release', day(n), 900.0 + n, signature='spiking',
                            sampled=300, clients=250, max_weight=4.0))
            rows.append(ping('release', day(n), 400.0, signature='stable',
                            sampled=100, clients=90, max_weight=4.0))
        pings.write(pings.parse(rows), day(14), day(1), TODAY, NOW,
                    dict(pings.settings(), top_signatures=2))
        run = models.start_run()
        run.status = 'ok'
        run.finished = NOW
        run.message = json.dumps({'pending_units': 0})
        db.session.commit()
        self.client = app.test_client()
        patches = (
            mock.patch.object(api, 'today_utc', return_value=TODAY),
            mock.patch.object(models, 'utcnow', return_value=NOW),
            mock.patch.object(api, 'releases', return_value=[]),
            mock.patch.object(api, 'next_release', return_value=None),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def view(self, endpoint, **params):
        response = self.client.get('/dashboard/api/' + endpoint,
                                   query_string=params)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def channel(self, **params):
        return self.view('channel', product='Firefox', channel='release',
                         days=30, **params)

    def test_channel(self):
        d = self.channel()
        p = d['daily']['pings']
        self.assertEqual(len(p['crashes']), len(d['daily']['start']))
        i = d['daily']['start'].index(day(1).isoformat())
        self.assertEqual((p['crashes'][i], p['major'][i], p['exact'][i]),
                         (50001.0, 150, False))
        self.assertIsNone(p['crashes'][d['daily']['start'].index(
            TODAY.isoformat())])
        self.assertNotIn('pings', d)
        rows = {r['signature']: r for r in d['signatures']}
        self.assertEqual(rows['spiking']['pings']['crashes'], 901.0)
        self.assertEqual(rows['spiking']['pings']['day'],
                         day(1).isoformat())
        # not among the kept signatures: below the day's cut
        self.assertIsNone(rows['dropping']['pings']['crashes'])
        self.assertEqual(rows['dropping']['pings']['below'], 400.0)

    def test_forecast(self):
        d = self.channel()
        p, start = d['daily']['pings'], d['daily']['start']
        last = start.index(day(1).isoformat())
        # none on processed days, then every day from today to the horizon
        self.assertEqual(p['forecast'][:last + 1], [None] * (last + 1))
        self.assertTrue(d['daily']['future'][-1])
        self.assertTrue(all(v is not None for v in p['forecast'][last + 1:]))
        for v in p['forecast'][last + 1:]:
            self.assertAlmostEqual(v, 50000, delta=2500)

    def test_forecast_when_yesterday_is_not_processed(self):
        models.PingDay.query.filter_by(day=day(1)).delete()
        db.session.commit()
        api.forget_caches()
        d = self.channel()
        p, start = d['daily']['pings'], d['daily']['start']
        self.assertIsNone(p['crashes'][start.index(day(1).isoformat())])
        self.assertIsNotNone(p['forecast'][start.index(day(1).isoformat())])
        self.assertIsNone(p['forecast'][start.index(day(2).isoformat())])

    def test_weekly_forecast(self):
        d = self.channel(granularity='week')
        p = d['daily']['pings']
        cur = d['daily']['partial'].index(True)
        # the processed days of the week and the forecast of the rest
        self.assertLess(p['days'][cur], 7)
        self.assertGreater(p['forecast'][cur], p['crashes'][cur])
        self.assertAlmostEqual(p['forecast'][cur], 7 * 50000, delta=7 * 2500)
        self.assertIsNone(p['forecast'][cur - 1])

    def test_weekly(self):
        d = self.channel(granularity='week')
        p = d['daily']['pings']
        full = [i for i, n in enumerate(p['days']) if n == 7]
        self.assertTrue(full)
        self.assertGreater(p['crashes'][full[0]], 7 * 50000)
        self.assertIsNone(p['clients'][full[0]])

    def test_signature(self):
        d = self.view('signature', product='Firefox', channel='release',
                      days=30, signature='spiking')
        self.assertEqual(d['row']['pings']['crashes'], 901.0)
        p = d['daily']['pings']
        i = d['daily']['start'].index(day(1).isoformat())
        self.assertEqual((p['crashes'][i], p['sampled'][i], p['clients'][i]),
                         (901.0, 300, 250))
        i = d['daily']['start'].index(day(3).isoformat())
        self.assertEqual(d['daily']['pings']['crashes'][i], 903.0)
        i = d['daily']['start'].index(TODAY.isoformat())
        self.assertAlmostEqual(p['forecast'][i], 900, delta=60)

    def test_unsupported_channel_and_summary(self):
        self.assertEqual(api.pings_daily('Firefox', 'esr', None, {
            'start': [TODAY.isoformat()], 'granularity': 'day'}, TODAY),
            (None, None))
        self.assertEqual(api.pings_daily('Fenix', 'release', None, {
            'start': [TODAY.isoformat()], 'granularity': 'day'}, TODAY),
            (None, None))
        d = self.view('summary', scope='all')
        self.assertTrue(d['pings_available'])
        for a in d['alerts']:
            self.assertIn('pings', a)


if __name__ == '__main__':
    unittest.main()
