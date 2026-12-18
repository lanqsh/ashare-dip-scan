import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scan
from outcomes import evaluate, summarize


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.rows = [[(date(2025, 1, 1)+timedelta(days=offset)).isoformat(), 10, 10, 11, 9, 100]
                     for offset in range(260)]
        self.signal = dict(status='B', stop=8, limit=10, target=12)

    def test_shortlist(self):
        from dashboard import shortlist
        records = {str(score): dict(baseline=dict(status='B', ratio=score), net_profit=1,
                                            float_cap=50_000_000_000, pe_ttm=20) for score in range(8)}
        records['0']['float_cap'] = 50_000_000_001
        records['1']['float_cap'] = 50_000_000_001
        records['7']['net_profit'] = -1
        records['6']['net_profit'] = 0
        records['5']['float_cap'] = 50_000_000_001
        records['4']['pe_ttm'] = 50
        del records['3']['net_profit']
        self.assertEqual(shortlist(records), ['5', '1', '0'])
        self.assertEqual(shortlist({'1': dict(records['1'], float_cap=50_000_000_000)}), [])

    def test_resume(self):
        def fetch(code, day, sources, period):
            sources[code+'/'+period] = 'fixture'
            return self.rows
        with TemporaryDirectory() as folder, patch.object(scan, 'fetch', side_effect=fetch) as mock:
            loader = scan.cached_loader(Path(folder), False)
            for _ in range(2):
                scan.snapshot(self.rows[-1][0], ['sh000000'], loader)
            self.assertEqual(mock.call_count, 3)

    def test_missing_amount(self):
        self.assertIsNone(scan.research({}, 100)['liquid'])
        self.assertTrue(scan.research(dict(source=['fixture'], amount20=100), 100)['liquid'])

    def test_fetch_historical(self):
        from datetime import datetime, timezone
        stamp = int(datetime(2026, 12, 11, tzinfo=timezone.utc).timestamp() * 1000)
        data = {'item': [dict(date_ms=stamp, open_price=2, close_price=2,
                              high_price=2, low_price=2, volume=100)]}
        sources = {}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')) as api:
            self.assertEqual(scan.fetch('sh000000', '2026-12-11', sources)[0][2], 2)
        self.assertEqual(api.call_args.args[0], '/api/a-share/prices/historical')
        self.assertEqual(sources['sh000000/day'], 'fixture')

    def test_fetch_ignores_excluded_daily_bar_before_price_conversion(self):
        from datetime import datetime, timezone
        def item(day, opening):
            return dict(date_ms=int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000),
                        open_price=opening, close_price=10, high_price=11, low_price=9, volume=100)
        data = {'item': [item('2026-12-17', 10), item('2026-12-18', None)]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            rows = scan.fetch('sh000300', '2026-12-17', {}, before='2026-12-18')
        self.assertEqual(rows, [['2026-12-17', 10, 10, 11, 9, 100]])

    def test_fetch_reports_missing_required_price_with_code_and_date(self):
        from datetime import datetime, timezone
        stamp = int(datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp() * 1000)
        data = {'item': [dict(date_ms=stamp, open_price=None, close_price=10,
                              high_price=11, low_price=9, volume=100)]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            with self.assertRaisesRegex(ValueError, 'sh000300.*2026-12-17.*open_price'):
                scan.fetch('sh000300', '2026-12-17', {}, before='2026-12-18')

    def test_snapshot_rejects_missing_benchmark_price(self):
        from datetime import datetime, timezone
        stamp = int(datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp() * 1000)
        data = {'item': [dict(date_ms=stamp, open_price=None, close_price=10,
                              high_price=11, low_price=9, volume=100)]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            with self.assertRaisesRegex(ValueError, '沪深300基准不可用') as raised:
                scan.snapshot('2026-12-17', {}, lambda code, day, sources:
                              scan.fetch(code, day, sources, before='2026-12-18'))
        self.assertIn('sh000300 2026-12-17 open_price', str(raised.exception.__cause__))

    def test_weekly_fetch_excludes_old_invalid_bar_but_keeps_current_week(self):
        from datetime import datetime, timezone
        start = date(2022, 1, 7)
        dates = [start + timedelta(weeks=index) for index in range(202)]
        dates.append(dates[-1] + timedelta(days=5))

        def item(day, volume):
            stamp = int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp() * 1000)
            return dict(date_ms=stamp, open_price=10, close_price=10,
                        high_price=11, low_price=9, volume=volume)

        data = {'item': [{'thscode': '600000.SH', 'item': [
            item(day, 0 if index == 0 else 100) for index, day in enumerate(dates)
        ]}]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            result = scan.fetch('sh600000', dates[-1].isoformat(), {}, 'week')

        self.assertEqual(len(result), 201)
        self.assertEqual(result[0][0], dates[-201].isoformat())
        self.assertEqual(result[-1][0], dates[-1].isoformat())
        self.assertEqual(len(result[:-1]), 200)

    def test_weekly_fetch_rejects_invalid_bar_in_required_window(self):
        from datetime import datetime, timezone
        start = date(2022, 1, 7)
        dates = [start + timedelta(weeks=index) for index in range(202)]
        items = [dict(date_ms=int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp() * 1000),
                      open_price=10, close_price=10, high_price=11, low_price=9,
                      volume=0 if index == 2 else 100)
                 for index, day in enumerate(dates)]
        data = {'item': [{'thscode': '600000.SH', 'item': items}]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            with self.assertRaisesRegex(ValueError, '行情无效.*volume=0.0'):
                scan.fetch('sh600000', dates[-1].isoformat(), {}, 'week')

    def test_weekly_fetch_rejects_out_of_order_old_rows(self):
        from datetime import datetime, timezone
        start = date(2022, 1, 7)
        dates = [start + timedelta(weeks=index) for index in range(203)]
        dates[0], dates[1] = dates[1], dates[0]
        items = [dict(date_ms=int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp() * 1000),
                      open_price=10, close_price=10, high_price=11, low_price=9, volume=100)
                 for day in dates]
        data = {'item': [{'thscode': '600000.SH', 'item': items}]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')):
            with self.assertRaisesRegex(ValueError, '周线日期顺序无效'):
                scan.fetch('sh600000', dates[-1].isoformat(), {}, 'week')

    def test_replay(self):
        day = self.rows[-1][0]
        with TemporaryDirectory() as folder:
            base = ['scan.py', day, '--scope', 'test', '--directory', folder, '--save']
            path = Path(folder)/'test'/f'{day}.json'
            def fixture(code, stamp, sources, period):
                sources[code+'/'+period] = 'fixture'
                return self.rows
            with patch.object(scan, 'fetch', fixture), patch('sys.argv', base+['--codes', 'sh000000']):
                scan.main()
            first = json.loads(path.read_bytes())
            with patch('sys.argv', base+['--snapshot', str(path.with_suffix('.snapshot.json'))]):
                scan.main()
            self.assertEqual(first, json.loads(path.read_bytes()))

    def test_t_plus_one(self):
        self.rows[1][4] = 7
        self.rows[2][3] = 13
        self.assertEqual(evaluate(self.rows, self.rows, self.signal, 10, 0, 0)[1][5]['touch'], '目标先触')
        self.rows[2][4] = 7
        self.assertEqual(evaluate(self.rows, self.rows, self.signal, 10, 0, 0)[1][5]['touch'], '顺序未知')

    def test_archive(self):
        record = dict(price=10, baseline=self.signal, dynamic=self.signal)
        report = dict(day=self.rows[-1][0], records={'stock': record}, buy=0, sell=0, atr=1.5)
        with closing(sqlite3.connect(':memory:')) as database:
            for pos in (1, 2):
                saved = dict(report, day=self.rows[pos][0], previous_day=self.rows[pos-1][0])
                scan.track(database, 'test', saved, True)
            result = summarize(database, 'test', report, dict(sh000300=self.rows, stock=self.rows))
            self.assertEqual(result['windows']['baseline/B/60']['count'], 1)
            self.assertEqual(result['windows']['dynamic/B/5']['net'], 0)