import errno
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import logging
import threading
import time
from argparse import Namespace
from functools import partial

import exchange_calendars as calendars
from flask import Flask, request, send_from_directory
from waitress import create_server
import scan

ROOT = Path(os.getenv('SCAN_DATA', Path(__file__).resolve().parent))
BEIJING = timezone(timedelta(hours=8))
app = Flask(__name__, static_folder=None)


def connect():
    ROOT.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(ROOT/'dashboard.sqlite', timeout=30)


def initialize():
    with closing(connect()) as db:
        db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS runs(day TEXT PRIMARY KEY, market_day TEXT, state TEXT, updated TEXT, summary TEXT);
            CREATE TABLE IF NOT EXISTS signals(day TEXT, code TEXT, payload TEXT, PRIMARY KEY(day,code));
            CREATE TABLE IF NOT EXISTS prices(code TEXT, stamp TEXT, close REAL, PRIMARY KEY(code,stamp));
        ''')


def shortlist(records):
    ranks = {'A右': 0, 'A左': 1, 'B': 2, 'C': 3}
    qualified = []
    for code, item in records.items():
        profit, cap, pe = item.get('net_profit'), item.get('float_cap'), item.get('pe_ttm')
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (profit, cap, pe)):
            continue
        if profit <= 0 or cap <= 50_000_000_000 or not 0 < pe < 50:
            continue
        signal = item['baseline']
        pending = signal['status'] == '待核'
        grade = next(iter(signal['pending']), None) if pending else signal['status']
        if grade not in ranks:
            continue
        score = item['rs'].get('5') if grade == 'C' else signal['ratio']
        qualified.append((pending, ranks[grade], -score if score is not None else math.inf, code))
    return [entry[-1] for entry in sorted(qualified)[:3]]


def financials(code, market_day, day):
    thscode = code[2:] + {'sh': '.SH', 'sz': '.SZ', 'bj': '.BJ'}[code[:2]]
    stage = '行情快照'
    try:
        price_data, _ = scan.api_get('/api/a-share/prices/snapshot', {'thscodes': thscode})
        quote = next((item for item in price_data.get('item', []) if item['thscode'] == thscode), None)
        if quote is None:
            raise ValueError(f'未返回 {thscode} 的行情')
        if not quote.get('last_price') or not quote.get('prev_price'):
            raise ValueError('行情缺失')
        quote_date = datetime.fromtimestamp(price_data['timestamp']/1000, BEIJING).date().isoformat()
        if quote_date < market_day:
            raise ValueError(f'行情过期: {quote_date}')
        stage = '集合竞价流通市值'
        cap_data, _ = scan.api_get('/api/a-share/auction/snapshot', {'thscodes': thscode, 'stage': 'final'})
        auction_item = next((item for item in cap_data.get('item', []) if item['thscode'] == thscode), None)
        if auction_item is None:
            raise ValueError(f'未返回 {thscode} 的竞价数据')
        cap = float(auction_item['float_market_cap'])
        stage = '利润表'
        finance_data, _ = scan.api_get('/api/a-share/financials/income-statements',
                                       {'thscode': thscode, 'period': 'quarterly', 'limit': '20'})
        reports = [row for row in finance_data.get('item', [])
                   if row.get('period_end_ms') and row['period_end_ms'] <= int(datetime.fromisoformat(day).replace(tzinfo=BEIJING).timestamp()*1000)
                   and datetime.fromtimestamp(row['report_date_ms']/1000, BEIJING).date().isoformat() <= day]
        reports.sort(key=lambda row: row['period_end_ms'])
        if not reports:
            raise ValueError(f'截至 {day} 没有已披露的利润表')
        latest = reports[-1]
        latest_year = datetime.fromtimestamp(latest['period_end_ms']/1000, BEIJING).date().year
        annual = next((row for row in reversed(reports)
                       if datetime.fromtimestamp(row['period_end_ms']/1000, BEIJING).date().year == latest_year
                       and datetime.fromtimestamp(row['period_end_ms']/1000, BEIJING).date().month == 12), None)
        year_rows = [row for row in reports
                     if datetime.fromtimestamp(row['period_end_ms']/1000, BEIJING).date().year == latest_year]
        if annual:
            cumulative_profit = float(annual['parent_holder_net_profit'])
        else:
            cumulative_profit = sum(float(row['parent_holder_net_profit']) for row in year_rows)
        profit = cumulative_profit
    except Exception as error:
        raise ValueError(f'{thscode} {stage}获取失败: {type(error).__name__}: {error}') from error

    if not all(math.isfinite(value) for value in (profit, cap)) or cap <= 0:
        raise ValueError('财务数据无效')
    period = datetime.fromtimestamp(latest['period_end_ms']/1000, BEIJING).date().isoformat()
    disclosed = datetime.fromtimestamp(latest['report_date_ms']/1000, BEIJING).date().isoformat()
    return dict(net_profit=profit, float_cap=cap, period=period, disclosed=disclosed)


def valuation(code, market_day):
    thscode = code[2:] + {'sh': '.SH', 'sz': '.SZ', 'bj': '.BJ'}[code[:2]]
    data, _ = scan.api_get('/api/a-share/valuations/snapshot', {'thscodes': thscode})
    timestamp = data.get('timestamp')
    if not timestamp or datetime.fromtimestamp(timestamp/1000, BEIJING).date().isoformat() < market_day:
        raise ValueError('估值数据缺失或过期')
    item = next((row for row in data.get('item', []) if row['thscode'] == thscode), None)
    if item is None:
        raise ValueError('估值数据缺失')
    return item.get('pe_ttm')


def publish(day, report, daily):
    selected = []
    candidates = {code: item for code, item in report['records'].items()
                  if item['baseline']['status'] in ('A左','A右','B','C','待核')}
    verified = {}
    failures = 0
    for code, item in candidates.items():
        try:
            verified[code] = dict(item, **financials(code, report['day'], day),
                                  pe_ttm=valuation(code, report['day']))
        except Exception:
            logging.exception('Financials %s', code)
            failures += 1
            report['errors'][code+'/finance'] = '财务数据缺失'
    if candidates and failures == len(candidates):
        raise ValueError('全部候选财务数据不可用')
    for rank, code in enumerate(shortlist(verified), 1):
        public = {key: value for key, value in verified[code].items() if key != 'review'}
        public['rank'] = rank
        selected.append((day, code, json.dumps(public, ensure_ascii=False, allow_nan=False)))
    summary = dict(market=report['market'], counts=report['counts'], valid=len(report['records']),
                   issues=len(report['errors']), iv=report['iv'], finance_missing=failures, picks=len(selected))
    with closing(connect()) as db, db:
        db.execute('DELETE FROM signals WHERE day=?', (day,))
        db.executemany('INSERT INTO signals VALUES (?,?,?)', selected)
        tracked = db.execute('SELECT DISTINCT code FROM signals').fetchall()
        db.executemany('INSERT OR REPLACE INTO prices VALUES (?,?,?)',
                       ((code, bar[0], bar[2]) for code, in tracked for bar in daily.get(code, [])))
        db.execute('INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)',
                   (day, report['day'], '完成', datetime.now(BEIJING).isoformat(timespec='seconds'), json.dumps(summary)))


def run(now):
    day = now.date().isoformat()
    calendar = calendars.get_calendar('XSHG')
    stamp = calendar.date_to_session(day, direction='previous')
    if str(stamp.date()) == day and now.hour < 16:
        stamp = calendar.previous_session(stamp)
    market_day = str(stamp.date())
    review_path = ROOT/'reviews'/f'{market_day}.json'
    review = json.loads(review_path.read_bytes()) if review_path.exists() else {}
    pool_path = ROOT/'pool.json'
    pool = json.loads(pool_path.read_bytes()) if pool_path.exists() else scan.constituents(market_day)
    load = partial(scan.fetch, before=day) if market_day < day else scan.fetch
    raw = scan.snapshot(market_day, pool, load)
    args = Namespace(day=market_day, atr=1.5, buy=0, sell=0)
    report = scan.screen(raw, review, args, True, load)
    with closing(connect()) as db:
        tracked = db.execute('SELECT DISTINCT code FROM signals').fetchall()
    for code, in tracked:
        if code not in pool:
            try:
                raw['daily'][code] = load(code, market_day, raw['sources'])
            except Exception:
                report['errors'][code] = '跟踪行情缺失'
                logging.exception('Tracking %s', code)
    publish(day, report, raw['daily'])


def tick(now):
    if now.weekday() >= 5 or now.hour < 9:
        return
    day = now.date().isoformat()
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state,updated FROM runs WHERE day=?', (day,)).fetchone()
        if row:
            delay = timedelta(minutes=15 if row[0] == '失败' else 120)
            if row[0] == '完成' or now-datetime.fromisoformat(row[1]) < delay:
                return
        db.execute('INSERT OR REPLACE INTO runs VALUES (?,NULL,?,?,NULL)', (day, '扫描中', now.isoformat()))
    try:
        run(now.replace(hour=9))
    except Exception:
        logging.exception('Scan failed %s', day)
        with closing(connect()) as db, db:
            db.execute('UPDATE runs SET state=?,updated=? WHERE day=?', ('失败', datetime.now(BEIJING).isoformat(), day))


def schedule():
    import auto_scan
    auto_scan_thread = threading.Thread(target=auto_scan.main, daemon=True, name='auto-scan')
    auto_scan_thread.start()

    while True:
        try:
            tick(datetime.now(BEIJING))
        except Exception:
            logging.exception('Scheduler error')
        time.sleep(10)


@app.get('/')
def home():
    return send_from_directory(app.root_path, 'dashboard.html')


@app.get('/api/board')
def board():
    with closing(connect()) as db:
        runs = db.execute('SELECT day,market_day,state,updated FROM runs ORDER BY day DESC').fetchall()
        day = request.args.get('day') or next((row[0] for row in runs if row[2]=='完成'), None)
        result = db.execute('SELECT summary FROM runs WHERE day=?', (day,)).fetchone()
        rows = db.execute('SELECT code,payload FROM signals WHERE day=?', (day,))
        records = {code: json.loads(payload) for code, payload in rows}
        return dict(day=day, runs=runs, summary=json.loads(result[0]) if result and result[0] else None,
                        stocks=[dict(records[code], code=code, rank=rank)
                            for rank, code in enumerate(shortlist(records), 1)])


@app.get('/api/prices/<code>')
def prices(code):
    with closing(connect()) as db:
        points = db.execute('SELECT stamp,close FROM prices WHERE code=? ORDER BY stamp', (code,)).fetchall()
        signals = db.execute('SELECT day,market_day,payload FROM signals JOIN runs USING(day) WHERE code=? ORDER BY day DESC', (code,))
        return dict(points=points, signals=[[day, stamp, json.loads(data)['baseline']['status']] for day, stamp, data in signals])


def main():
    scan.configure_logging()
    host = os.getenv('HOST', '0.0.0.0')
    port = int(os.getenv('PORT', '8096'))

    try:
        server = create_server(app, host=host, port=port)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            logging.error(
                'Dashboard cannot start: %s:%s is already in use. '
                'Stop the existing instance or choose another PORT.',
                host, port,
            )
            raise SystemExit(1) from None
        raise

    initialize()
    threading.Thread(target=schedule, daemon=True).start()
    server.run()


if __name__ == '__main__':
    main()