import json
from collections import Counter, defaultdict
from statistics import mean


def evaluate(rows, benchmark, signal, price, buy, sell):
    if len(benchmark) < 2:
        return '未到期', {}
    prices = {row[0]: row for row in rows}
    if benchmark[0][0] not in prices:
        return '缺历史', {}
    if abs(prices[benchmark[0][0]][2]-price) > 0.0001:
        return '复权或价格变化', {}
    path = []
    for day, *_ in benchmark[1:61]:
        if day not in prices:
            break
        path.append(prices[day])
    if not path:
        return '缺次日行情', {}
    entry = path[0][1]
    watch = signal['status'] == 'C'
    if path[0][3] == path[0][4]:
        return '次日一字', {}
    if not watch and not (signal['stop'] < entry <= (signal.get('limit') or 0)):
        return '超出入场区间', {}
    result = {}
    first = None
    for offset, bar in enumerate(path, 1):
        if offset > 1 and not watch and not first:
            stop, target = signal['stop'], signal['target']
            if bar[1] <= stop or bar[1] >= target:
                first = '止损先触' if bar[1] <= stop else '目标先触'
            elif bar[4] <= stop and bar[3] >= target:
                first = '顺序未知'
            elif bar[4] <= stop or bar[3] >= target:
                first = '止损先触' if bar[4] <= stop else '目标先触'
        if offset in (5, 10, 20, 60):
            net = 100*(bar[2]*(1-sell)/(entry*(1+buy))-1)
            result[offset] = dict(net=net, excess=net-100*(benchmark[offset][2]/benchmark[1][1]-1),
                                  mfe=100*(max(item[3] for item in path[:offset])/entry-1),
                                  mae=100*(min(item[4] for item in path[:offset])/entry-1),
                                  touch='仅观察' if watch else first or '未触及')
    if len(path) < min(60, len(benchmark)-1):
        return '中途缺行情', result
    return ('已满60日' if len(path) == 60 else '窗口未满'), result


def summarize(db, scope, report, daily):
    index = daily['sh000300']
    positions = {bar[0]: pos for pos, bar in enumerate(index)}
    groups = defaultdict(list)
    outcomes = defaultdict(Counter)
    query = 'SELECT day,payload FROM scans WHERE scope=? AND day>=? AND day<? ORDER BY day'
    previous = {}
    for stamp, payload in db.execute(query, (scope, index[0][0], report['day'])):
        if stamp not in positions:
            continue
        saved = json.loads(payload)
        pos = positions[stamp]
        for code, record in saved['records'].items():
            for mode in ('baseline', 'dynamic'):
                if mode == 'dynamic' and saved.get('atr') != report['atr']:
                    continue
                signal = record[mode]
                grade = signal['status']
                if grade not in ('A左', 'A右', 'B', 'C'):
                    continue
                key = (mode, code, grade)
                duplicate = previous.get(key) == pos-1
                previous[key] = pos
                if duplicate:
                    continue
                label = f'{mode}/{grade}'
                if code not in report['records']:
                    outcomes[label]['缺当期行情'] += 1
                    continue
                status, windows = evaluate(daily[code], index[pos:], signal, record['price'],
                                           report['buy'], report['sell'])
                outcomes[label][status] += 1
                for size, values in windows.items():
                    groups[f'{label}/{size}'].append(values)
    stats = {}
    for label, samples in groups.items():
        stats[label] = dict(count=len(samples), positive_pct=100*mean(row['net'] > 0 for row in samples),
                            touch=Counter(row['touch'] for row in samples),
                            **{key: mean(row[key] for row in samples) for key in ('net', 'excess', 'mfe', 'mae')})
    return dict(start=index[0][0], coverage=dict(outcomes), windows=stats)