import argparse
import json
import logging
import math
import re
import sqlite3
import os
import sys
import time
from datetime import timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from tempfile import NamedTemporaryFile
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import mean

import xlrd
import exchange_calendars as calendars

from indicators import analyze, grade, relative, trend
from outcomes import summarize


API_MAX_ATTEMPTS = 3
API_RETRYABLE_STATUS_CODES = frozenset((408, 429, 500, 502, 503, 504))


class TimestampFormatter(logging.Formatter):
    def format(self, record):
        timestamp = self.formatTime(record, self.datefmt)
        message = super().format(record)
        return '\n'.join(f'{timestamp} - {line}' for line in message.splitlines())


def configure_logging():
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stdout))

    formatter = TimestampFormatter(
        '%(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )
    for handler in root.handlers:
        handler.setFormatter(formatter)


def api_get(path, params=None):
    key = os.getenv('API_KEY') or os.getenv('FINANCIAL_API_KEY')
    if not key:
        raise RuntimeError('请在 .env 中配置 API_KEY')
    query = '?' + urlencode(params) if params else ''
    url = f'{API_BASE}{path}{query}'
    request = Request(url, headers={'X-api-key': key, 'Accept': 'application/json'})

    for attempt in range(API_MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
            break
        except HTTPError as error:
            if error.code not in API_RETRYABLE_STATUS_CODES or attempt + 1 == API_MAX_ATTEMPTS:
                raise RuntimeError(f'API 网络请求失败: {error}') from error
            error.close()
            retry_error = error
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if attempt + 1 == API_MAX_ATTEMPTS:
                raise RuntimeError(f'API 网络请求失败: {error}') from error
            retry_error = error

        delay = 2 ** attempt
        logging.warning(
            '%s 请求失败，第 %s/%s 次尝试后将在 %s 秒后重试: %s',
            path, attempt + 1, API_MAX_ATTEMPTS, delay, retry_error,
        )
        time.sleep(delay)

    if payload.get('code') != 0:
        raise ValueError(f"API 请求失败: {payload.get('code')} {payload.get('message')}")
    return payload.get('data'), url


def _load_dotenv():
    path = Path(__file__).resolve().parent.parent/'.env'
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()
API_BASE = os.getenv('FINANCIAL_API_BASE', 'https://fuyao.aicubes.cn').rstrip('/')


def constituents(day):
    pool = {}
    expected_date = date.fromisoformat(day)
    calendar = calendars.get_calendar('XSHG')
    session = calendar.date_to_session(day, direction='previous')
    previous = calendar.previous_session(session) if session.date() == expected_date else session
    valid_dates = {expected_date.strftime('%Y%m%d'), previous.strftime('%Y%m%d')}
    exchanges = {'上海证券交易所': 'sh', '深圳证券交易所': 'sz', '北京证券交易所': 'bj'}
    base = 'https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons'
    for index in ('000510', '000300', '931068'):
        url = f'{base}/{index}cons.xls'
        try:
            with urlopen(url, timeout=30) as response:
                sheet = xlrd.open_workbook(file_contents=response.read()).sheet_by_index(0)
        except (HTTPError, URLError, TimeoutError, xlrd.XLRDError) as error:
            raise RuntimeError(f'{index} 指数成分股下载或解析失败: {error}') from error
        if sheet.nrows <= 1:
            raise ValueError(f'{index} 指数成分股为空')
        file_date = str(sheet.cell_value(1, 0))
        if file_date not in valid_dates:
            raise ValueError(f'{index} 成分日期不符：行情日 {day}，名单日期 {file_date}；只接受行情日或上一交易日')
        for pos in range(1, sheet.nrows):
            row = sheet.row_values(pos)
            if len(row) < 8 or str(row[0]) != file_date or row[1] != index:
                raise ValueError(f'{index} 成分日期或代码不一致，行 {pos + 1}')
            code, name, exchange = row[4], row[5], row[7]
            if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code) or exchange not in exchanges:
                raise ValueError(f'{index} 成分股代码或交易所无效: {code} {exchange}')
            pool[exchanges[exchange] + code] = name or code
        if file_date != expected_date.strftime('%Y%m%d'):
            logging.warning('%s 使用上一交易日成分股：名单日期 %s，行情日 %s；成分可能已变化',
                            index, file_date, day)
        else:
            logging.info('%s 成分股名单日期 %s，行情日 %s', index, file_date, day)
    return pool


def thscode_to_code(thscode):
    ticker, exchange = thscode.split('.')
    return {'SH': 'sh', 'SZ': 'sz', 'BJ': 'bj'}[exchange.upper()] + ticker


def fetch(code, day, sources, period='day', *, before=None):
    if not re.fullmatch(r'(sh|sz|bj)[0-9]{6}', code):
        raise ValueError(code)
    interval = {'day': '1d', 'week': '1w'}.get(period)
    if interval is None:
        raise ValueError(f'不支持的行情周期: {period}')
    shanghai = timezone(timedelta(hours=8))
    start = int(datetime.combine(date.fromisoformat(day) - timedelta(days=3650 if interval == '1w' else 500), datetime.min.time(), shanghai).timestamp()*1000)
    end = int(datetime.combine(date.fromisoformat(day) + timedelta(days=1), datetime.min.time(), shanghai).timestamp()*1000)
    thscode = code[2:] + { 'sh': '.SH', 'sz': '.SZ', 'bj': '.BJ' }[code[:2]]
    if period == 'week':
        data, url = api_get('/api/a-share/prices/historical-batch',
                            {'thscodes': thscode, 'interval': interval, 'start': start, 'end': end, 'adjust': 'forward'})
        groups = data.get('item', [])
        raw = next((group.get('item', []) for group in groups if group.get('thscode') == thscode), [])
    else:
        data, url = api_get('/api/a-share/prices/historical',
                            {'thscode': thscode, 'interval': interval, 'start': start, 'end': end, 'adjust': 'forward'})
        raw = data.get('item', [])
    rows = []
    for item in raw:
        stamp = datetime.fromtimestamp(item['date_ms']/1000, shanghai).date().isoformat()
        if before and period == 'day' and stamp >= before:
            continue
        values = []
        for field in ('open_price', 'close_price', 'high_price', 'low_price', 'volume'):
            try:
                values.append(float(item[field]))
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f'{code} {stamp} {field} 行情缺失或无效') from error
        rows.append([stamp, *values])
    if interval == '1w':
        rows = [row for index, row in enumerate(rows)
                if index == len(rows)-1 or date.fromisoformat(row[0]).isocalendar()[:2] !=
                date.fromisoformat(rows[index+1][0]).isocalendar()[:2]]
        if any(left[0] >= right[0] for left, right in zip(rows, rows[1:])):
            raise ValueError('周线日期顺序无效')
        rows = rows[-201:]
    target = rows[-1][0] if before and period == 'week' and rows else day
    rows = validate(rows, target, 1)
    sources[code+'/'+period] = url
    return rows


def validate(rows, day, minimum):
    if len(rows) < minimum or rows[-1][0] != day:
        raise ValueError('历史不足或行情日期不符')
    previous = ''
    for stamp, opening, close, high, low, volume in rows:
        date.fromisoformat(stamp)
        if not (stamp > previous and 0 < low <= min(opening, close) <= max(opening, close) <= high
                and math.isfinite(high) and math.isfinite(volume) and volume > 0):
            raise ValueError(
                f'{stamp} 行情无效: previous={previous!r}, open={opening}, close={close}, '
                f'high={high}, low={low}, volume={volume}'
            )
        previous = stamp
    return rows


def write_json(path, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
    with NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as stream:
        stream.write(payload)
    Path(stream.name).replace(path)


def cached_loader(folder, refresh):
    def load(code, day, sources, period='day'):
        if not re.fullmatch(r'(sh|sz|bj)[0-9]{6}', code):
            raise ValueError('无效代码')
        path = folder / day / f'{code}.{period}.json'
        key = code+'/'+period
        minimum = 252 if period == 'day' else 200
        if path.exists() and not refresh:
            try:
                saved = json.loads(path.read_bytes())
                rows = validate(saved['rows'], day, minimum)
                sources[key] = saved['source']
                return rows
            except (ValueError, TypeError, KeyError, IndexError):
                logging.warning('行情缓存无效，重新获取: %s', path, exc_info=True)
        rows = fetch(code, day, sources, period)
        if len(rows) >= minimum:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json(path, dict(rows=rows, source=sources[key]))
        return rows
    return load


def snapshot(day, pool, loader=None, workers=3):
    load = loader or fetch
    result = dict(day=day, names=pool, daily={}, weekly={}, errors={}, sources={})
    def collect(code):
        try:
            return load(code, day, result['sources'])
        except (KeyError, IndexError, AttributeError, ValueError, TypeError, RuntimeError) as error:
            if code == 'sh000300':
                raise ValueError('沪深300基准不可用') from error
            logging.warning('日线获取失败 %s 行情日 %s', code, day, exc_info=True)
            result['errors'][code] = str(error)
    result['daily']['sh000300'] = validate(collect('sh000300'), day, 252)
    codes = ['sh000852', *pool]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for code, rows in zip(codes, executor.map(collect, codes)):
            if rows:
                result['daily'][code] = rows
    result['retrieved'] = datetime.now(timezone.utc).isoformat()
    return result


def research(checks, minimum):
    weights = dict(cap=15, revenue=15, roe3=15, profit_growth=15, cash=15,
                   margin=10, stability=5, turnover=10)
    ranks = checks.get('percentiles') or {}
    quality = None
    amount = checks.get('amount20')
    if not checks.get('source') or type(amount) not in (float, int) or not 0 <= amount < math.inf:
        amount = None
    if (checks.get('source') and checks.get('industry') and isinstance(ranks, dict)
            and all(type(ranks.get(key)) in (float, int) and 0 <= ranks[key] <= 100 for key in weights)):
        quality = sum(ranks[key]*weight for key, weight in weights.items())/100
    liquid = True if not minimum else None if amount is None else amount >= minimum
    return dict(quality=quality, amount20=amount, liquid=liquid)


def screen(raw, review, args, online=False, loader=None):
    day = raw['day']
    if args.day != day or review.get('day', day) != day or (review and 'day' not in review):
        raise ValueError('复核或快照日期不匹配')
    daily = raw['daily']
    index = validate(daily['sh000300'], day, 252)
    market = {'沪深300': trend(index), 'close': index[-1][2], 'return5': 100*(index[-1][2]/index[-6][2]-1)}
    errors = dict(raw.get('errors', {}))
    try:
        market['中证1000'] = trend(validate(daily['sh000852'], day, 200))
    except (KeyError, ValueError) as error:
        logging.warning('中证1000 行情校验失败，行情日 %s', day, exc_info=True)
        errors['sh000852'] = str(error)
    records = {}
    breadth = Counter()
    iv = review.get('iv') if review.get('iv_source') else None
    for code, name in raw['names'].items():
        try:
            rows = validate(daily[code], day, 252)
        except (KeyError, ValueError, TypeError) as error:
            if code not in errors:
                logging.warning('股票日线校验失败 %s 行情日 %s', code, day, exc_info=True)
            errors.setdefault(code, str(error))
            continue
        data = analyze(rows, index, args.atr)
        price = data['price']
        breadth['up'] += price > rows[-2][2]
        breadth['low60'] += rows[-1][4] < min(row[4] for row in rows[-61:-1])
        for size in (20, 60):
            breadth[f'above{size}'] += price > mean(row[2] for row in rows[-size:])
        checks = dict(review.get('stocks', {}).get(code, {}))
        data.update(research(checks, getattr(args, 'min_amount', 0)))
        if checks.get('clear') is True and checks.get('verified_close') != price:
            checks.pop('clear')
            errors[code] = '收盘价未交叉确认'
            logging.warning('收盘价未交叉确认 %s 行情日 %s', code, day)
        industry = checks.get('industry')
        if industry:
            try:
                sector = validate(review['sectors'][industry], day, 61)
                if [row[0] for row in sector[-61:]] != [row[0] for row in index[-61:]]:
                    raise ValueError('行业交易日不匹配')
                data.update(industry=industry, sector_rs=relative(sector, index), stock_rs=relative(rows, sector))
            except (KeyError, ValueError, TypeError) as error:
                logging.warning('行业行情校验失败 %s 行业 %s 行情日 %s', code, industry, day, exc_info=True)
                errors[code+'/sector'] = str(error)
        def evaluate(dynamic):
            return grade(data, checks, iv, dynamic, args.buy, args.sell)
        if any(evaluate(mode)['status'] not in ('未命中', '排除') for mode in (False, True)):
            try:
                if online:
                    raw['weekly'][code] = (loader or fetch)(code, day, raw['sources'], 'week')
                weeks = [bar for bar in raw['weekly'][code] if bar[0] <= day and
                         (date.fromisoformat(bar[0]).isocalendar()[:2] != date.fromisoformat(day).isocalendar()[:2]
                          or date.fromisoformat(day).weekday() == 4 or review.get('week_end') is True)]
                validate(weeks, weeks[-1][0], 200)
                if (date.fromisoformat(day)-date.fromisoformat(weeks[-1][0])).days > 10:
                    raise ValueError('周线过期')
                data['weekly'] = 100*(price/mean(row[2] for row in weeks[-200:])-1)
            except (KeyError, ValueError, IndexError, AttributeError, TypeError, RuntimeError) as error:
                logging.warning('周线获取或校验失败 %s 行情日 %s', code, day, exc_info=True)
                errors[code+'/week'] = str(error)
        records[code] = dict(name=name, **data, baseline=evaluate(False), dynamic=evaluate(True), review=checks)
    if not records:
        raise ValueError(f'无有效行情，检查输入或数据源 {list(errors.items())[:3]}')
    market['pool_pct'] = {key: 100*count/len(records) for key, count in breadth.items()}
    counts = Counter(item['baseline']['status'] for item in records.values())
    counts['行情不足'] = len(raw['names'])-len(records)
    return dict(day=day, market=market, counts=counts, errors=errors, records=records, iv=iv,
                previous_day=index[-2][0], retrieved=raw.get('retrieved'), iv_source=review.get('iv_source'))


def track(db, scope, report, save):
    db.execute('CREATE TABLE IF NOT EXISTS scans(scope TEXT, day TEXT, payload TEXT, PRIMARY KEY(scope,day))')
    last = db.execute('SELECT payload FROM scans WHERE scope=? AND day=?',
                      (scope, report['previous_day'])).fetchone()
    previous = json.loads(last[0])['records'] if last else {}
    ranks = {'未命中': 0, 'C': 1, 'B': 2, 'A左': 3, 'A右': 3}
    for code, item in report['records'].items():
        old = previous.get(code, {})
        before = old.get('baseline', {}).get('status')
        current = item['baseline']['status']
        item['previous'] = before
        if before not in ranks or current not in ranks:
            item['change'] = '不可比'
        elif before == current:
            item['change'] = '维持'
        elif not ranks[before] or not ranks[current]:
            item['change'] = '新增' if ranks[current] else '退出'
        else:
            delta = ranks[current]-ranks[before]
            item['change'] = '升级' if delta > 0 else '降级' if delta < 0 else '换型'
        if ranks.get(current, 0):
            item['streak'] = old.get('streak', 0)+1
            item['first'] = old.get('first', report['day'])
    if save:
        db.execute('INSERT OR REPLACE INTO scans VALUES (?,?,?)',
                   (scope, report['day'], json.dumps(report, ensure_ascii=False, allow_nan=False)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('day', type=lambda value: date.fromisoformat(value).isoformat())
    parser.add_argument('--scope', default='indices')
    parser.add_argument('--directory', type=Path, default=Path.home()/'.gridweaver'/'ashare-dip')
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument('--pool', type=Path)
    inputs.add_argument('--snapshot', type=Path)
    inputs.add_argument('--codes', nargs='+')
    parser.add_argument('--review', type=Path)
    parser.add_argument('--save', action='store_true')
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--workers', type=int, choices=range(1, 7), default=1)
    parser.add_argument('--min-amount', type=float, default=0)
    parser.add_argument('--atr', type=float, default=1.5)
    parser.add_argument('--buy', type=float, default=0.0)
    parser.add_argument('--sell', type=float, default=0.0)
    args = parser.parse_args()
    if not 0 <= args.min_amount < math.inf:
        parser.error('最低成交额无效')
    if not re.fullmatch(r'[\w-]+', args.scope) or ((args.codes or args.pool) and args.scope == 'indices'):
        parser.error('自定义股票池需指定独立 --scope，仅用字母、数字、下划线或短横线')
    if not (0 <= args.buy < 1 and 0 <= args.sell < 1 and 0 < args.atr < math.inf):
        parser.error('费率或 ATR 倍数无效')
    def read(path):
        return json.loads(path.read_text(encoding='utf-8-sig'))
    folder = args.directory/args.scope
    folder.mkdir(parents=True, exist_ok=True)
    loader = cached_loader(args.directory/'quotes', args.refresh)
    if args.snapshot:
        raw = read(args.snapshot)
        if raw.get('scope') != args.scope:
            parser.error('快照股票池不匹配')
    else:
        if args.pool:
            pool = read(args.pool)
        elif args.codes:
            pool = {code: code for code in args.codes}
        else:
            pool = constituents(args.day)
        raw = snapshot(args.day, pool, loader, args.workers)
        raw['scope'] = args.scope
    review = read(args.review) if args.review else {}
    report = screen(raw, review, args, not args.snapshot, loader)
    report.update(scope=args.scope, buy=args.buy, sell=args.sell, atr=args.atr, sources=raw.get('sources'))
    report['min_amount'] = args.min_amount
    if not args.snapshot:
        write_json(folder/f'{args.day}.snapshot.json', raw)
    with closing(sqlite3.connect(folder/'history.sqlite')) as db, db:
        scope = f'v2:{args.scope}:{args.buy}:{args.sell}'
        if args.min_amount:
            scope += f':amount={args.min_amount}'
        track(db, scope, report, args.save)
        report['outcomes'] = summarize(db, scope, report, raw['daily'])
    output = folder/f'{args.day}.json'
    write_json(output, report)
    logging.info(f'{output} {dict(report["counts"])}')


if __name__ == '__main__':
    configure_logging()
    main()