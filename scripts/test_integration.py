import errno
import io
import logging
import sys
import json
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import auto_scan
import dashboard
import scan
from indicators import entry_limit, grade


class DashboardIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = patch.object(dashboard, 'ROOT', Path(self.temp.name))
        self.root.start()
        self.addCleanup(self.root.stop)
        dashboard.initialize()
        dashboard.app.config['TESTING'] = True
        self.client = dashboard.app.test_client()

    @staticmethod
    def record(code='sh600000', pe=20):
        return dict(name=code, net_profit=100, float_cap=60_000_000_000,
                    pe_ttm=pe, rs={'5': 2},
                    baseline=dict(status='B', ratio=4, pending={}),
                    dynamic=dict(status='C', ratio=None, pending={}))

    def test_routes_empty_and_published(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(self.client.get('/api/board').get_json()['stocks'], [])
        self.assertEqual(self.client.get('/api/prices/sh600000').get_json(),
                         {'points': [], 'signals': []})
        report = dict(day='2026-12-11', records={'sh600000': self.record()},
                      errors={}, market={'close': 10}, counts={'B': 1}, iv=None)
        bars = {'sh600000': [['2026-12-11', 9, 10, 11, 8, 100]]}
        with patch.object(dashboard, 'financials', return_value=dict(
                net_profit=100, float_cap=60_000_000_000)), \
             patch.object(dashboard, 'valuation', return_value=20):
            dashboard.publish('2026-12-14', report, bars)
        board = self.client.get('/api/board?day=2026-12-14').get_json()
        self.assertEqual(board['stocks'][0]['code'], 'sh600000')
        self.assertEqual(board['summary']['picks'], 1)
        prices = self.client.get('/api/prices/sh600000').get_json()
        self.assertEqual(prices['points'], [['2026-12-11', 10.0]])
        self.assertEqual(prices['signals'], [['2026-12-14', '2026-12-11', 'B']])

    def test_shortlist_rejects_bad_pe_before_ranking(self):
        records = {'sh600000': self.record(pe=50),
                   'sh600001': self.record(pe=20)}
        records['sh600000']['baseline']['ratio'] = 8
        self.assertEqual(dashboard.shortlist(records), ['sh600001'])

    def test_shortlist_pe_boundaries(self):
        for value in (None, 0, -1, 50, float('nan'), float('inf')):
            with self.subTest(pe=value):
                self.assertEqual(dashboard.shortlist({'sh600000': self.record(pe=value)}), [])
        self.assertEqual(dashboard.shortlist({'sh600000': self.record(pe=49.99)}), ['sh600000'])

    def test_tick_runs_once_and_records_failure(self):
        now = datetime(2026, 12, 14, 9, tzinfo=dashboard.BEIJING)
        with patch.object(dashboard, 'run', side_effect=ValueError('fixture')) as run:
            dashboard.tick(now)
        self.assertEqual(run.call_count, 1)
        with closing(dashboard.connect()) as db:
            self.assertEqual(db.execute('SELECT state FROM runs').fetchone()[0], '失败')
            db.execute("UPDATE runs SET state='完成' WHERE day=?", (now.date().isoformat(),))
            db.commit()
        with patch.object(dashboard, 'run') as run:
            dashboard.tick(now + timedelta(minutes=30))
            run.assert_not_called()

    def test_publish_rejects_all_unavailable_financials(self):
        report = dict(day='2026-12-11', records={'sh600000': self.record()},
                      errors={}, market={}, counts={}, iv=None)
        with patch.object(dashboard, 'financials', side_effect=ValueError('fixture')):
            with self.assertRaisesRegex(ValueError, '全部候选财务数据不可用'):
                dashboard.publish('2026-12-14', report, {})
        self.assertIn('sh600000/finance', report['errors'])

    def test_valuation_checks_code_and_timestamp(self):
        stamp = int(datetime(2026, 12, 11, 12, tzinfo=dashboard.BEIJING).timestamp() * 1000)
        data = {'timestamp': stamp, 'item': [{'thscode': '600000.SH', 'pe_ttm': 20}]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')) as api:
            self.assertEqual(dashboard.valuation('sh600000', '2026-12-11'), 20)
            self.assertEqual(api.call_args.args[0], '/api/a-share/valuations/snapshot')
            with self.assertRaisesRegex(ValueError, '过期'):
                dashboard.valuation('sh600000', '2026-12-14')

    def test_financials_uses_disclosed_report_and_single_price_snapshot(self):
        def stamp(day):
            return int(datetime.fromisoformat(day).replace(tzinfo=dashboard.BEIJING).timestamp() * 1000)
        responses = {
            '/api/a-share/prices/snapshot': {'timestamp': stamp('2026-12-11'),
                'item': [{'thscode': '600000.SH', 'last_price': 10, 'prev_price': 9}]},
            '/api/a-share/auction/snapshot': {'item': [
                {'thscode': '600000.SH', 'float_market_cap': 60_000_000_000}]},
            '/api/a-share/financials/income-statements': {'item': [
                {'period_end_ms': stamp('2026-09-30'), 'report_date_ms': stamp('2026-10-30'),
                 'parent_holder_net_profit': 123},
                {'period_end_ms': stamp('2026-12-31'), 'report_date_ms': stamp('2027-03-01'),
                 'parent_holder_net_profit': 999}]},
        }
        with patch.object(scan, 'api_get', side_effect=lambda path, params: (responses[path], 'fixture')) as api:
            data = dashboard.financials('sh600000', '2026-12-11', '2026-12-14')
        self.assertEqual(data['net_profit'], 123)
        self.assertEqual(data['period'], '2026-09-30')
        self.assertEqual([call.args[0] for call in api.call_args_list].count('/api/a-share/prices/snapshot'), 1)

    def test_financials_identifies_missing_quote_and_api_failure(self):
        with patch.object(scan, 'api_get', return_value=({'item': []}, 'fixture')):
            with self.assertRaisesRegex(ValueError, '600000.SH 行情快照.*未返回'):
                dashboard.financials('sh600000', '2026-12-11', '2026-12-14')
        with patch.object(scan, 'api_get', side_effect=RuntimeError('API 请求失败: 4001 limit')):
            with self.assertRaisesRegex(ValueError, '行情快照.*4001 limit') as raised:
                dashboard.financials('sh600000', '2026-12-11', '2026-12-14')
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)

    def test_dashboard_does_not_start_scheduler_when_port_is_in_use(self):
        with patch.object(dashboard.scan, 'configure_logging'), \
             patch.object(dashboard, 'create_server',
                          side_effect=OSError(errno.EADDRINUSE, 'Address already in use')), \
             patch.object(dashboard.threading, 'Thread') as thread, \
             self.assertLogs(level='ERROR') as logs:
            with self.assertRaises(SystemExit) as raised:
                dashboard.main()

        self.assertEqual(raised.exception.code, 1)
        thread.assert_not_called()
        self.assertIn('is already in use', logs.output[0])

    def test_dashboard_starts_scheduler_only_after_server_bind(self):
        events = []
        server = unittest.mock.Mock()
        server.run.side_effect = lambda: events.append('run')

        def create_server(*args, **kwargs):
            events.append('bind')
            return server

        thread = unittest.mock.Mock()
        thread.start.side_effect = lambda: events.append('scheduler')
        with patch.object(dashboard.scan, 'configure_logging'), \
             patch.object(dashboard, 'create_server', side_effect=create_server), \
             patch.object(dashboard, 'initialize', side_effect=lambda: events.append('initialize')), \
             patch.object(dashboard.threading, 'Thread', return_value=thread) as make_thread:
            dashboard.main()

        self.assertEqual(events, ['bind', 'initialize', 'scheduler', 'run'])
        make_thread.assert_called_once_with(target=dashboard.schedule, daemon=True)


class CandidatePoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = patch.object(dashboard, 'ROOT', Path(self.temp.name))
        self.root.start()
        self.addCleanup(self.root.stop)
        dashboard.initialize()

    def test_initialize_then_enter_scheduler(self):
        class StopLoop(Exception):
            pass
        def initialize(day):
            with closing(dashboard.connect()) as db:
                db.execute('CREATE TABLE candidate_pool(code TEXT PRIMARY KEY, name TEXT, data TEXT, updated TEXT)')
                db.commit()
        with patch.object(auto_scan, 'init_candidate_pool', side_effect=initialize) as init, \
             patch.object(auto_scan.time, 'sleep', side_effect=StopLoop), \
             patch.object(auto_scan, 'should_scan', return_value=False):
            with self.assertRaises(StopLoop):
                auto_scan.main()
        init.assert_called_once()

    def test_scan_pool_uses_data_directory_and_limits_actual_loads(self):
        with closing(dashboard.connect()) as db:
            db.execute('CREATE TABLE candidate_pool(code TEXT PRIMARY KEY, name TEXT, data TEXT, updated TEXT)')
            db.execute("INSERT INTO candidate_pool VALUES ('sh600000','stock','{}','2026-12-11')")
            db.commit()
        events = []
        def load(code, day, sources, period='day'):
            events.append(('load', code))
            return []
        def snapshot(day, pool, loader, workers):
            loader('sh000300', day, {})
            loader('sh600000', day, {})
            return {}
        report = dict(day='2026-12-11', previous_day='2026-12-10', records={})
        with patch.object(scan, 'cached_loader', return_value=load) as cache, \
             patch.object(auto_scan, 'rate_limit', side_effect=lambda *args: events.append(('limit', args[0]))), \
             patch.object(scan, 'snapshot', side_effect=snapshot), \
             patch.object(scan, 'screen', return_value=report):
            auto_scan.scan_pool('2026-12-11')
        self.assertEqual(cache.call_args.args[0], Path(self.temp.name) / 'quotes')
        self.assertEqual(events, [('limit', 'quote_sh000300'), ('load', 'sh000300'),
                                  ('limit', 'quote_sh600000'), ('load', 'sh600000')])
        self.assertTrue((Path(self.temp.name) / 'pool' / '2026-12-11.json').exists())
        self.assertTrue((Path(self.temp.name) / 'pool' / 'history.sqlite').exists())

    def test_candidate_filters(self):
        pool = {'sh688001': 'skip', 'sz300001': 'skip', 'sh600000': 'keep',
                'sh600001': 'loss', 'sh600002': 'small'}
        def financials(code, market_day, day):
            return dict(net_profit=-1 if code == 'sh600001' else 1,
                        float_cap=1 if code == 'sh600002' else 60_000_000_000)
        with patch.object(scan, 'constituents', return_value=pool), \
             patch.object(auto_scan, 'financials', side_effect=financials), \
             patch.object(auto_scan, 'rate_limit'):
            candidates = auto_scan.init_candidate_pool('2026-12-11')
        self.assertEqual(list(candidates), ['sh600000'])

    def test_candidate_initialization_failure_is_retryable(self):
        with patch.object(scan, 'constituents', return_value={'sh600000': 'stock'}), \
             patch.object(auto_scan, 'financials', side_effect=ValueError('fixture')), \
             patch.object(auto_scan, 'rate_limit'), patch.object(auto_scan.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, '全部候选池财务数据不可用'):
                auto_scan.init_candidate_pool('2026-12-11')
        with closing(dashboard.connect()) as db:
            table = db.execute("SELECT name FROM sqlite_master WHERE name='candidate_pool'").fetchone()
        self.assertIsNone(table)

    def test_candidate_failure_logs_cause_and_stock(self):
        with patch.object(scan, 'constituents', return_value={'sz000630': 'stock'}), \
             patch.object(scan, 'api_get', side_effect=RuntimeError('API 请求失败: 4001 limit')), \
             patch.object(auto_scan, 'rate_limit'), patch.object(auto_scan.time, 'sleep'), \
             self.assertLogs(level='WARNING') as logs:
            with self.assertRaisesRegex(ValueError, '全部候选池财务数据不可用'):
                auto_scan.init_candidate_pool('2026-12-11')
        message = '\n'.join(logs.output)
        self.assertIn('sz000630', message)
        self.assertIn('行情快照', message)
        self.assertIn('RuntimeError: API 请求失败: 4001 limit', message)

    def test_initialization_retries_after_failure(self):
        class StopLoop(Exception):
            pass
        with patch.object(auto_scan, 'init_candidate_pool', side_effect=[ValueError('fixture'), None]) as init, \
             patch.object(auto_scan.time, 'sleep', side_effect=[None, StopLoop]), \
             patch.object(auto_scan, 'should_scan', return_value=False):
            with self.assertRaises(StopLoop):
                auto_scan.main()
        self.assertEqual(init.call_count, 2)

    def test_schedule_window(self):
        for hour, expected in ((0, True), (8, True), (9, False), (14, False), (15, True), (23, True)):
            self.assertEqual(auto_scan.should_scan(datetime(2026, 12, 14, hour)), expected)


class IndicatorBoundaryTests(unittest.TestCase):
    def test_entry_limit_and_grade_evidence(self):
        self.assertEqual(entry_limit(8, 16, 3), 10)
        self.assertIsNone(entry_limit(10, 8, 3))
        data = dict(stop=8, target=16, atr_stop=7, targets=[15], price=10,
                    rs={'5': 2}, contraction=0.5, draw=20, base=15,
                    daily=-1, dry=False, flip=False, liquid=True)
        checks = {'clear': True, 'source': ['fixture'], 'cheap': True}
        self.assertEqual(grade(data, checks)['status'], 'B')
        pending = grade(data, dict(checks, cheap=None))
        self.assertEqual(pending['status'], 'C')
        self.assertIn('B', pending['pending'])
        self.assertEqual(grade(data, dict(checks, clear=False))['status'], '排除')
        self.assertEqual(grade(data, checks, dynamic=True)['status'], 'C')

    def test_symbol_and_invalid_price_data(self):
        self.assertEqual(scan.thscode_to_code('600000.SH'), 'sh600000')
        with self.assertRaises(ValueError):
            scan.fetch('invalid', '2026-12-11', {})
        with self.assertRaises(ValueError):
            scan.validate([['2026-12-11', 10, 10, 9, 8, 100]], '2026-12-11', 1)


class UpstreamContractTests(unittest.TestCase):
    def test_snapshot_logs_individual_loader_failure(self):
        from datetime import date
        rows = [[(date(2025, 1, 1) + timedelta(days=offset)).isoformat(), 10, 10, 11, 9, 100]
                for offset in range(260)]
        def loader(code, day, sources):
            if code == 'sz000630':
                raise ValueError('fixture upstream error')
            return rows
        with self.assertLogs(level='WARNING') as logs:
            result = scan.snapshot(rows[-1][0], {'sz000630': 'stock'}, loader)
        self.assertEqual(result['errors']['sz000630'], 'fixture upstream error')
        self.assertIn('sz000630', logs.output[0])
        self.assertIn('fixture upstream error', logs.output[0])

    def test_api_response_and_business_error(self):
        def response(payload):
            return io.BytesIO(json.dumps(payload).encode())
        with patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', return_value=response({'code': 0, 'data': {'item': [1]}})):
            self.assertEqual(scan.api_get('/fixture')[0], {'item': [1]})
        with patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', return_value=response({'code': 4001, 'message': 'rate limit'})):
            with self.assertRaisesRegex(ValueError, '4001'):
                scan.api_get('/fixture')

    def test_api_get_retries_transient_connection_failure(self):
        response = io.BytesIO(json.dumps({'code': 0, 'data': {'item': [1]}}).encode())
        with patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', side_effect=[
                 RemoteDisconnected('connection closed'), response,
             ]) as urlopen, \
             patch.object(scan.time, 'sleep') as sleep:
            self.assertEqual(scan.api_get('/fixture')[0], {'item': [1]})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_api_get_reports_failure_after_retry_limit(self):
        with patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', side_effect=RemoteDisconnected('connection closed')) as urlopen, \
             patch.object(scan.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'API 网络请求失败: connection closed'):
                scan.api_get('/fixture')
        self.assertEqual(urlopen.call_count, scan.API_MAX_ATTEMPTS)

    def test_api_get_retries_truncated_response(self):
        broken = unittest.mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = IncompleteRead(b'partial', 100)
        response = io.BytesIO(json.dumps({'code': 0, 'data': {'item': [1]}}).encode())
        with patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', side_effect=[broken, response]) as urlopen, \
             patch.object(scan.time, 'sleep') as sleep:
            self.assertEqual(scan.api_get('/fixture')[0], {'item': [1]})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)
        broken.__exit__.assert_called_once()

    def test_truncated_stock_response_does_not_abort_snapshot_or_cache_partial_data(self):
        from datetime import date
        rows = [[(date(2025, 1, 1) + timedelta(days=offset)).isoformat(), 10, 10, 11, 9, 100]
                for offset in range(260)]
        broken = unittest.mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = IncompleteRead(b'partial', 100)
        with TemporaryDirectory() as folder, \
             patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', return_value=broken) as urlopen, \
             patch.object(scan.time, 'sleep') as sleep, \
             self.assertLogs(level='WARNING'):
            cached = scan.cached_loader(Path(folder), False)

            def loader(code, day, sources):
                if code == 'sz000630':
                    return cached(code, day, sources)
                return rows

            result = scan.snapshot(rows[-1][0], {'sz000630': 'stock'}, loader, workers=1)
            self.assertNotIn('sz000630', result['daily'])
            self.assertIn('IncompleteRead', result['errors']['sz000630'])
            self.assertFalse((Path(folder) / rows[-1][0] / 'sz000630.day.json').exists())
        self.assertEqual(urlopen.call_count, scan.API_MAX_ATTEMPTS)
        self.assertEqual(sleep.call_count, scan.API_MAX_ATTEMPTS - 1)

    def test_truncated_benchmark_response_still_fails_snapshot(self):
        broken = unittest.mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = IncompleteRead(b'partial', 100)
        with TemporaryDirectory() as folder, \
             patch.dict('os.environ', {'API_KEY': 'fixture'}), \
             patch.object(scan, 'urlopen', return_value=broken) as urlopen, \
             patch.object(scan.time, 'sleep'), \
             self.assertLogs(level='WARNING'):
            with self.assertRaisesRegex(ValueError, '沪深300基准不可用') as raised:
                scan.snapshot('2026-12-11', {}, scan.cached_loader(Path(folder), False))
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertIsInstance(raised.exception.__cause__.__cause__, IncompleteRead)
        self.assertEqual(urlopen.call_count, scan.API_MAX_ATTEMPTS)

    def test_timestamp_formatter_prefixes_stack_trace_lines(self):
        formatter = scan.TimestampFormatter(
            '%(levelname)s - %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S',
        )
        try:
            raise ValueError('fixture')
        except ValueError:
            record = logging.LogRecord(
                'test', logging.ERROR, __file__, 1, 'request failed', (), sys.exc_info(),
            )

        lines = formatter.format(record).splitlines()
        timestamp = lines[0].split(' - ', 1)[0]
        self.assertTrue(all(line.startswith(timestamp + ' - ') for line in lines))
        self.assertTrue(any('Traceback' in line for line in lines))

    def test_constituents_merge_and_weekly_fetch(self):
        row = ['20261211', '000510', 'index', 'index', '600000', 'stock', 'stock', '上海证券交易所']
        sheet = unittest.mock.Mock(nrows=2)
        sheet.row_values.side_effect = lambda _: row
        sheet.cell_value.side_effect = lambda pos, col: row[col]
        workbook = unittest.mock.Mock()
        workbook.sheet_by_index.return_value = sheet
        def open_workbook(file_contents):
            row[1] = file_contents.decode()
            return workbook
        def open_url(url, timeout):
            code = url.split('/')[-1][:6]
            return io.BytesIO(code.encode())
        with patch.object(scan, 'urlopen', side_effect=open_url) as download, \
             patch.object(scan.xlrd, 'open_workbook', side_effect=open_workbook):
            self.assertEqual(scan.constituents('2026-12-11'), {'sh600000': 'stock'})
            self.assertEqual(download.call_count, 3)
        stamp = int(datetime(2026, 12, 11, 12, tzinfo=dashboard.BEIJING).timestamp() * 1000)
        row = dict(date_ms=stamp, open_price=10, close_price=10, high_price=11, low_price=9, volume=100)
        data = {'item': [{'thscode': '600000.SH', 'item': [row]}]}
        with patch.object(scan, 'api_get', return_value=(data, 'fixture')) as api:
            self.assertEqual(scan.fetch('sh600000', '2026-12-11', {}, 'week')[0][2], 10)
            self.assertEqual(api.call_args.args[0], '/api/a-share/prices/historical-batch')

    def test_constituents_reject_stale_or_empty_index(self):
        sheet = unittest.mock.Mock(nrows=2)
        row = ['20261209', '000510', '', '', '600000', 'stock', '', '上海证券交易所']
        sheet.row_values.return_value = row
        sheet.cell_value.side_effect = lambda pos, col: row[col]
        workbook = unittest.mock.Mock()
        workbook.sheet_by_index.return_value = sheet
        with patch.object(scan, 'urlopen', side_effect=lambda *args, **kwargs: io.BytesIO(b'xls')), \
             patch.object(scan.xlrd, 'open_workbook', return_value=workbook):
            with self.assertRaisesRegex(ValueError, '成分日期不符'):
                scan.constituents('2026-12-11')
            row[0] = '20261214'
            with self.assertRaisesRegex(ValueError, '成分日期不符'):
                scan.constituents('2026-12-11')
            row[0], row[1] = '20261210', '999999'
            with self.assertRaisesRegex(ValueError, '日期或代码不一致'):
                scan.constituents('2026-12-11')
            sheet.nrows = 1
            with self.assertRaisesRegex(ValueError, '成分股为空'):
                scan.constituents('2026-12-11')

    def test_constituents_accept_previous_session_and_warn(self):
        row = ['20261211', '000510', '', '', '600000', 'stock', '', '上海证券交易所']
        sheet = unittest.mock.Mock(nrows=2)
        sheet.row_values.side_effect = lambda _: row
        sheet.cell_value.side_effect = lambda pos, col: row[col]
        workbook = unittest.mock.Mock()
        workbook.sheet_by_index.return_value = sheet
        def open_workbook(file_contents):
            row[1] = file_contents.decode()
            return workbook
        def open_url(url, timeout):
            return io.BytesIO(url.split('/')[-1][:6].encode())
        with patch.object(scan, 'urlopen', side_effect=open_url), \
             patch.object(scan.xlrd, 'open_workbook', side_effect=open_workbook), \
             self.assertLogs(level='WARNING') as logs:
            self.assertEqual(scan.constituents('2026-12-14'), {'sh600000': 'stock'})
        self.assertEqual(len(logs.output), 3)
        self.assertTrue(all('20261211' in line and '2026-12-14' in line for line in logs.output))


if __name__ == '__main__':
    unittest.main()
