from decimal import Decimal, ROUND_FLOOR
from math import log, sqrt
from statistics import mean, stdev


def entry_limit(stop, target, minimum, buy=0, sell=0, tick=0.01):
    stop, target, minimum, buy, sell, tick = map(
        lambda value: Decimal(str(value)), (stop, target, minimum, buy, sell, tick)
    )
    if not (0 < stop < target and minimum > 0 and tick > 0 and 0 <= buy < 1 and 0 <= sell < 1):
        return None
    ceiling = (target + minimum * stop) * (1 - sell) / ((1 + minimum) * (1 + buy))
    price = (ceiling / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    return float(price) if price > stop else None


def trend(rows):
    close = [bar[2] for bar in rows]
    levels = [close[-1], *(mean(close[-size:]) for size in (20, 60, 200))]
    if levels[0] > levels[1] > levels[2] > levels[3]:
        return '多头'
    if levels[0] < levels[1] < levels[2] < levels[3]:
        return '空头'
    return '交错'


def relative(rows, benchmark):
    prices = {bar[0]: bar[2] for bar in rows}
    result = {}
    for size in (5, 20, 60):
        start, end = benchmark[-size-1], benchmark[-1]
        if start[0] in prices and end[0] in prices:
            result[str(size)] = 100 * (prices[end[0]] / prices[start[0]] - end[2] / start[2])
    return result


def analyze(rows, benchmark, multiple=1.5):
    dates, opens, close, highs, lows, volumes = zip(*rows)
    price = close[-1]
    volatility = stdev(log(close[pos]/close[pos-1]) for pos in range(-60, 0)) * sqrt(244)
    base = 15 if volatility < .30 else 25 if volatility < .50 else 35
    draw = 100 * (max(highs[-252:]) - price) / max(highs[-252:])
    averages = [mean(close[-size:]) for size in (50, 120, 200)]
    peaks = [highs[pos] for pos in range(-60, -2)
             if highs[pos] > max(highs[pos-2:pos]) and highs[pos] > max(highs[pos+1:pos+3] if pos < -3 else highs[-2:])]
    targets = sorted({level for level in averages + peaks if level > price})[:3]
    ranges = [max(highs[pos], close[pos-1]) - min(lows[pos], close[pos-1]) for pos in range(-20, 0)]
    contraction = mean(ranges[-5:])/mean(ranges) if sum(ranges) else None
    floor = min(lows[-10:])
    def volume(pos):
        return mean(volumes[len(volumes)+pos-49:len(volumes)+pos+1])
    dry = mean(volumes[-3:]) < volume(-1)/2 and any(
        close[pos] < close[pos-1] and volumes[pos] >= 2*volume(pos) for pos in range(-15, 0))
    flip = next((dict(day=dates[back], level=level, broken=dates[low])
                 for back in (-1, -2, -3) if volumes[back] >= 1.2*volume(back) and price >= opens[back]
                 for low in range(back-1, back-4, -1)
                 for level in (min(lows[low-20:low]), mean(close[low-200:low]))
                 if lows[low] < level < close[back]), None)
    atr = mean(ranges[-14:])
    slope = 100*(averages[-1]/mean(close[-220:-20])-1)
    zones = []
    for level in sorted(value for value in averages+peaks if value > price):
        if not zones or level-zones[-1]['low'] > atr/2:
            zones.append(dict(low=level, high=level, levels=1))
        else:
            zones[-1]['high'] = level
            zones[-1]['levels'] += 1
    trough = min(range(-30, -5), key=lows.__getitem__)
    retest = (abs(lows[-1]-lows[trough]) <= atr/2 and price > lows[trough]
              and volumes[-1] < volumes[trough] and max(close[trough+1:-1]) > lows[trough]+atr)
    breakout = price > max(highs[-21:-1]) and volumes[-1] >= 1.5*mean(volumes[-21:-1])
    lower, upper = min(lows[-60:]), max(highs[-60:])
    midpoint = (lower+upper)/2
    sides = [value > midpoint for value in close[-60:] if abs(value-midpoint) > atr/2]
    crosses = sum(left != right for left, right in zip(sides, sides[1:]))
    grid = dict(lower=lower, upper=upper, crossings=crosses, step=atr,
                range_candidate=abs(slope) <= 2 and crosses >= 4 and 0 < 4*atr <= upper-lower)
    return dict(price=price, draw=draw, base=base, daily=100*(price-averages[-1])/averages[-1],
                slope200=slope, retest=retest, breakout=breakout, zones=zones[:3], grid=grid,
                stop=floor*.97, target=averages[0], atr_stop=floor-multiple*mean(ranges[-14:]),
                targets=targets, dry=dry, flip=flip, contraction=contraction, rs=relative(rows, benchmark))


def grade(data, checks, iv=None, dynamic=False, buy=0, sell=0):
    stop, target = data['stop'], data['target']
    if dynamic:
        stop, target = data['atr_stop'], next(iter(data['targets']), None)
    price = data['price']
    cost = price*(1+buy)
    ratio = (target*(1-sell)-cost)/(cost-stop*(1-sell)) if target and 0 < stop < price and target*(1-sell) > cost else None
    weekly = data.get('weekly')
    strength = data['rs'].get('5')
    tight = data['contraction'] is not None and data['contraction'] < .6
    eligible = data['draw'] >= data['base']
    below = data['daily'] < 0
    rules = [
        ('A右', 3, eligible and data['flip'], {'RS5': None if strength is None else strength >= 2}),
        ('A左', 4, below and data['dry'] and data['draw'] >= data['base']+10,
         {'week': None if weekly is None else abs(weekly) <= 10, 'iv': None if iv is None else iv > 25}),
        ('B', 3, below and (data['dry'] or tight), {'cheap': checks.get('cheap')}),
        ('C', 0, eligible and abs(data['daily']) <= 2, {})]
    result = dict(stop=stop, target=target, ratio=ratio, status='未命中', pending={})
    if checks.get('clear') is False or data.get('liquid') is False:
        return dict(result, status='排除')
    for label, minimum, active, evidence in rules:
        if not active or (minimum and (ratio is None or ratio + 1e-12 < minimum)):
            continue
        evidence.update(clear=checks.get('clear'), source=bool(checks.get('source')) or None,
                amount20=data.get('liquid', True))
        if False in evidence.values():
            continue
        missing = [key for key, value in evidence.items() if value is not True]
        limit = entry_limit(stop, target, minimum, buy, sell) if minimum else None
        if missing:
            result['pending'][label] = dict(missing=missing, limit=limit)
            result['status'] = '待核'
        else:
            return dict(result, status=label, limit=limit)
    return result