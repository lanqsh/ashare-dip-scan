import json
import sqlite3
import sys
import time
import logging
from contextlib import closing
from datetime import datetime, timezone, timedelta
from argparse import Namespace
import exchange_calendars as calendars
import scan
import dashboard
from dashboard import financials, connect

BEIJING = timezone(timedelta(hours=8))
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout
)
sys.stdout.reconfigure(line_buffering=True)

REQUEST_INTERVAL = {}

def rate_limit(key, min_interval=1):
    now = time.time()
    last = REQUEST_INTERVAL.get(key, 0)
    if now - last < min_interval:
        wait = min_interval - (now - last)
        time.sleep(wait)
    REQUEST_INTERVAL[key] = time.time()

def init_candidate_pool(day):
    logging.info('开始建立候选池')
    pool = scan.constituents(day)

    candidates = {}
    stats = {'科创板': 0, '创业板': 0, '市值不符': 0, '亏损': 0, '失败': 0}

    for code, name in pool.items():
        if code.startswith('sh688') or code.startswith('sz300'):
            stats['科创板' if code.startswith('sh688') else '创业板'] += 1
            continue

        try:
            rate_limit(f'finance_{code}', 1)
            data = financials(code, day, day)

            if data['net_profit'] <= 0:
                stats['亏损'] += 1
                continue
            if data['float_cap'] <= 50_000_000_000:
                stats['市值不符'] += 1
                continue

            candidates[code] = dict(name=name, **data)
            logging.info(f'✓ {code} {name} 市值{data["float_cap"]/100_000_000:.0f}亿')
            sys.stdout.flush()

        except Exception:
            stats['失败'] += 1
            logging.warning('✗ %s %s 财务数据处理失败', code, name, exc_info=True)
            sys.stdout.flush()
            time.sleep(1)

    attempted = len(pool) - stats['科创板'] - stats['创业板']
    if attempted and stats['失败'] == attempted:
        raise ValueError('全部候选池财务数据不可用')

    with closing(connect()) as db:
        db.execute('CREATE TABLE IF NOT EXISTS candidate_pool(code TEXT PRIMARY KEY, name TEXT, data TEXT, updated TEXT)')
        for code, data in candidates.items():
            db.execute('INSERT OR REPLACE INTO candidate_pool VALUES (?,?,?,?)',
                      (code, data['name'], json.dumps(data), day))
        db.commit()

    logging.info(f'候选池建立完成: {len(candidates)} 只 | 排除: {stats}')
    sys.stdout.flush()
    return candidates

def scan_pool(market_day):
    with closing(connect()) as db:
        rows = db.execute('SELECT code, name FROM candidate_pool').fetchall()

    pool = {code: name for code, name in rows}
    logging.info(f'扫描候选池 {len(pool)} 只股票')

    cached = scan.cached_loader(dashboard.ROOT/'quotes', False)

    def loader(code, day, sources, period='day'):
        rate_limit(f'quote_{code}', 1)
        return cached(code, day, sources, period)

    raw = scan.snapshot(market_day, pool, loader, workers=1)
    args = Namespace(day=market_day, atr=1.5, buy=0, sell=0, min_amount=0)
    report = scan.screen(raw, {}, args, True, loader)

    output_dir = dashboard.ROOT/'pool'
    output_dir.mkdir(parents=True, exist_ok=True)
    scan.write_json(output_dir/f'{market_day}.json', report)

    with closing(sqlite3.connect(output_dir/'history.sqlite')) as db:
        scan.track(db, 'pool:v1', report, True)
        db.commit()

    return report

def should_scan(now):
    hour = now.hour
    return 15 <= hour or hour < 9

def main():
    with closing(connect()) as db:
        exists = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='candidate_pool'").fetchone()

    calendar = calendars.get_calendar('XSHG')
    now = datetime.now(BEIJING)
    day = now.date().isoformat()
    stamp = calendar.date_to_session(day, direction='previous')
    if str(stamp.date()) == day and now.hour < 16:
        stamp = calendar.previous_session(stamp)
    market_day = str(stamp.date())

    while not exists:
        logging.info('候选池未建立，启动初始化')
        try:
            init_candidate_pool(market_day)
        except Exception:
            logging.exception('候选池初始化失败，60 秒后重试')
            time.sleep(60)
            now = datetime.now(BEIJING)
            day = now.date().isoformat()
            stamp = calendar.date_to_session(day, direction='previous')
            if str(stamp.date()) == day and now.hour < 16:
                stamp = calendar.previous_session(stamp)
            market_day = str(stamp.date())
        else:
            exists = True
    logging.info('候选池已存在，启动定时扫描 (15:00-09:00 每分钟)')
    last_scan = None

    while True:
        now = datetime.now(BEIJING)

        if not should_scan(now):
            time.sleep(300)
            continue

        day = now.date().isoformat()
        stamp = calendar.date_to_session(day, direction='previous')
        if str(stamp.date()) == day and now.hour < 16:
            stamp = calendar.previous_session(stamp)
        market_day = str(stamp.date())

        if last_scan == market_day:
            time.sleep(60)
            continue

        try:
            logging.info(f'开始扫描 {market_day}')
            report = scan_pool(market_day)
            logging.info(f'完成 - 有效:{len(report["records"])} 异常:{len(report["errors"])} 信号:{dict(report["counts"])}')
            last_scan = market_day
        except Exception:
            logging.exception('扫描失败')

        time.sleep(60)

if __name__ == '__main__':
    main()
