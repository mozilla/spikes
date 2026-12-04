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
from spikes.dashboard import api, config, models, pings, scoring
from tests.test_dashboard_pipeline import DBTestCase, seed_channel


TODAY = datetime.date(2026, 9, 2)
NOW = datetime.datetime(2026, 9, 2, 12, 0, 0)
YESTERDAY = TODAY - datetime.timedelta(days=1)
KEY = {'REDASH_API_KEY': 'test-key'}


def day(n):
    """*n* days before today."""
    return TODAY - datetime.timedelta(days=n)


def total(channel, d, est, major=150, sampled=None, max_weight=1.0):
    return {'channel': channel, 'day': d.isoformat(), 'signature': '',
            'est': est, 'sampled': sampled or int(est),
            'clients': int(est) // 2, 'max_weight': max_weight,
            'major': major}


def sig(channel, d, name, est, sampled=None, clients=None, max_weight=1.0):
    return {'channel': channel, 'day': d.isoformat(), 'signature': name,
            'est': est, 'sampled': sampled or int(est),
            'clients': clients or int(est) // 2,
            'max_weight': max_weight, 'major': None}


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
            total('release', day(1), 1234.5, major=150, max_weight=3.2),
            sig('release', day(1), 'A', 600.0, sampled=200, max_weight=3.2),
            sig('release', day(1), 'B', 12.0),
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
        return [r for r in self.rows if self._in_range(sql, r['day'])]

    @staticmethod
    def _in_range(sql, d):
        start, end = sql.split("date BETWEEN '")[1].split("'")[0], \
            sql.split("' AND '")[1].split("'")[0]
        return start <= d <= end


class RefreshTest(DBTestCase):

    def setUp(self):
        super().setUp()
        self.previous = config.override(
            history_days=10, products=['Firefox'],
            channels={'Firefox': ['beta', 'release']},
            crash_pings={'chunk_days': 7, 'top_signatures': 3,
                         'give_up_days': 4})
        self.ids = models.series_ids('Firefox', 'release',
                                     ['A', 'B', 'C', 'D'])
        models.series_ids('Firefox', 'release@current', ['A'])
        db.session.commit()
        self.env = mock.patch.dict(os.environ, KEY)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        config.restore(self.previous)
        super().tearDown()

    def refresh(self, fake, now=NOW):
        with mock.patch.object(pings, 'query', fake):
            return pings.maybe_refresh(now)

    def test_disabled_without_key(self):
        fake = FakeQuery()
        with mock.patch.dict(os.environ, {'REDASH_API_KEY': ''}):
            self.assertIsNone(self.refresh(fake))
        self.assertEqual(fake.calls, [])

    def test_newest_chunk_first_then_backfill(self):
        rows = []
        for n in range(2, 11):  # yesterday is not processed yet
            for channel in ('beta', 'release'):
                rows.append(total(channel, day(n), 1000.0 + n))
            rows += [sig('release', day(n), 'A', 500.0, sampled=100,
                         clients=80, max_weight=5.0),
                     sig('release', day(n), 'B', 50.0),
                     sig('release', day(n), 'unknown', 20.0)]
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
        fake.rows.append(total('release', YESTERDAY, 900.0, major=151))
        fake.rows.append(total('beta', YESTERDAY, 300.0, major=152))
        fake.rows.append(sig('release', YESTERDAY, 'A', 30.0))
        info = self.refresh(fake, later)
        self.assertEqual((info['start'], info['end']),
                         (YESTERDAY.isoformat(), YESTERDAY.isoformat()))
        stored = models.load_ping_days('Firefox', 'release', YESTERDAY)
        self.assertEqual(stored[YESTERDAY].major, 151)
        self.assertEqual(stored[YESTERDAY].cutoff, 0.0)  # nothing was cut
        self.assertIsNone(self.refresh(fake, later))

    def test_old_days_without_data_are_given_up(self):
        fake = FakeQuery([total('release', day(2), 10.0),
                          total('beta', day(2), 10.0)])
        self.refresh(fake)
        stored = models.load_ping_days('Firefox', 'release', day(10))
        # within give_up_days: asked for again later
        self.assertFalse(stored[day(3)].complete)
        # older: the ingest has nothing and never will
        self.assertTrue(stored[day(5)].complete)
        self.assertIsNone(stored[day(5)].crashes)

    def test_stored_day_is_not_erased(self):
        fake = FakeQuery([total('release', day(2), 10.0)])
        self.refresh(fake)
        fake.rows = []
        with mock.patch.object(pings, 'query', fake):
            pings.write({}, day(3), day(1), TODAY, NOW, pings.settings())
        stored = models.load_ping_days('Firefox', 'release', day(3))
        self.assertEqual(stored[day(2)].crashes, 10.0)

    def test_timeout_and_failure(self):
        info = self.refresh(FakeQuery(error=pings.QueryTimeout('slow')))
        self.assertEqual(info['pending'], 'slow')
        self.assertEqual(models.load_ping_days('Firefox', 'release',
                                               day(10)), {})
        # still running on STMO: asked again at the next run
        fake = FakeQuery(error=pings.QueryError('HTTP 500'))
        info = self.refresh(fake, NOW + datetime.timedelta(minutes=5))
        self.assertEqual(info['error'], 'HTTP 500')
        # a failure waits failure_retry_minutes
        self.assertIsNone(self.refresh(fake,
                                       NOW + datetime.timedelta(minutes=10)))
        self.assertIsNotNone(self.refresh(
            FakeQuery(), NOW + datetime.timedelta(minutes=25)))

    def test_prune_keeps_totals(self):
        self.refresh(FakeQuery([total('release', day(2), 10.0),
                                sig('release', day(2), 'A', 5.0)]))
        models.prune_pings(TODAY)
        self.assertEqual(models.load_ping_daily(self.ids.values(), day(10)),
                         {})
        self.assertEqual(models.load_ping_days('Firefox', 'release',
                                               day(2))[day(2)].crashes, 10.0)
        # an orphan series goes with its ping rows
        self.refresh(FakeQuery([total('release', day(2), 10.0),
                                sig('release', day(2), 'A', 5.0)]),
                     NOW + datetime.timedelta(hours=2))
        models.prune(TODAY, 120, 3, 365, 10, 60, 30, 30)
        self.assertIsNone(models.get_series('Firefox', 'release', 'A'))


class ApiPingsTest(DBTestCase):

    def setUp(self):
        super().setUp()
        self.previous = config.override(products=['Firefox'],
                                        channels={'Firefox': ['release']},
                                        scopes=['all'])
        self.ids = seed_channel('Firefox', 'release', TODAY, NOW)
        scoring.score_channel('Firefox', 'release', TODAY, NOW)
        rows = []
        for n in range(1, 15):
            rows.append(total('release', day(n), 50000.0 + n, major=150,
                              max_weight=4.0))
            rows.append(sig('release', day(n), 'spiking', 900.0 + n,
                            sampled=300, clients=250, max_weight=4.0))
            rows.append(sig('release', day(n), 'stable', 400.0,
                            sampled=100, clients=90, max_weight=4.0))
        pings.write(pings.parse(rows), day(14), day(1), TODAY, NOW,
                    dict(pings.settings(), top_signatures=2))
        run = models.start_run()
        run.status = 'ok'
        run.finished = NOW
        run.message = json.dumps({'pending_units': 0})
        db.session.commit()
        self.client = app.test_client()
        self.patches = [mock.patch.object(api, 'today_utc',
                                          return_value=TODAY),
                        mock.patch.object(models, 'utcnow',
                                          return_value=NOW),
                        mock.patch.object(api, 'releases', return_value=[]),
                        mock.patch.object(api, 'next_release',
                                          return_value=None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        config.restore(self.previous)
        super().tearDown()

    def test_channel(self):
        r = self.client.get('/dashboard/api/channel?product=Firefox'
                            '&channel=release&days=30')
        d = r.get_json()
        p = d['daily']['pings']
        self.assertEqual(len(p['crashes']), len(d['daily']['start']))
        i = d['daily']['start'].index(day(1).isoformat())
        self.assertEqual((p['crashes'][i], p['major'][i], p['exact'][i]),
                         (50001.0, 150, False))
        self.assertIsNone(p['crashes'][d['daily']['start'].index(
            TODAY.isoformat())])
        self.assertEqual(d['pings']['day'], day(1).isoformat())
        self.assertEqual(len(d['pings']['recent']), 7)
        self.assertGreater(d['pings']['recent'][0]['reports'], 10000)
        rows = {r['signature']: r for r in d['signatures']}
        self.assertEqual(rows['spiking']['pings']['crashes'], 901.0)
        self.assertEqual(rows['spiking']['pings']['day'],
                         day(1).isoformat())
        # not among the kept signatures: below the day's cut
        self.assertIsNone(rows['dropping']['pings']['crashes'])
        self.assertEqual(rows['dropping']['pings']['below'], 400.0)

    def test_weekly(self):
        d = self.client.get('/dashboard/api/channel?product=Firefox'
                            '&channel=release&days=30&granularity=week'
                            ).get_json()
        p = d['daily']['pings']
        full = [i for i, n in enumerate(p['days']) if n == 7]
        self.assertTrue(full)
        self.assertGreater(p['crashes'][full[0]], 7 * 50000)
        self.assertIsNone(p['clients'][full[0]])

    def test_signature(self):
        d = self.client.get('/dashboard/api/signature?product=Firefox'
                            '&channel=release&days=30&signature=spiking'
                            ).get_json()
        recent = d['pings']['recent']
        self.assertEqual(recent[0]['day'], day(1).isoformat())
        self.assertEqual((recent[0]['crashes'], recent[0]['sampled'],
                          recent[0]['clients']), (901.0, 300, 250))
        self.assertGreater(recent[0]['reports'], 0)
        self.assertEqual(d['row']['pings']['crashes'], 901.0)
        i = d['daily']['start'].index(day(3).isoformat())
        self.assertEqual(d['daily']['pings']['crashes'][i], 903.0)

    def test_unsupported_channel_and_summary(self):
        self.assertIsNone(api.pings_daily('Firefox', 'esr', None, {
            'start': [TODAY.isoformat()], 'granularity': 'day'}, TODAY))
        self.assertIsNone(api.pings_summary('Fenix', 'release', None, None,
                                            TODAY))
        d = self.client.get('/dashboard/api/summary?scope=all').get_json()
        self.assertTrue(d['pings_available'])
        for a in d['alerts']:
            self.assertIn('pings', a)


if __name__ == '__main__':
    unittest.main()
