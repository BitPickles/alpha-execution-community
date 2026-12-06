"""Hourly realized returns from settled trade groups across independent strategy ledgers."""
from decimal import Decimal, DecimalException, localcontext
from time import time_ns


HOUR = 3_600_000
DAY = 24 * HOUR


def _day_start(stamp):
    return ((stamp + 8 * HOUR) // DAY) * DAY - 8 * HOUR


def _credit(totals, strategy_id, name, stamp, amount, count):
    row = totals.setdefault(strategy_id, dict(strategyId=strategy_id, name=name, lastAtMs=stamp,
                                              netUsdt=Decimal(0), settledCount=0))
    if stamp >= row['lastAtMs']:
        row.update(name=name, lastAtMs=stamp)
    row['netUsdt'] += amount
    row['settledCount'] += count


def _contributions(totals):
    return [dict(row, netUsdt=format(row['netUsdt'], 'f')) for row in totals.values()]


def summarize(records, observed_at=None, *, attributed=False):
    end = observed_at if observed_at is not None else time_ns() // 1_000_000
    start = (end // HOUR) * HOUR - 31 * DAY
    today = _day_start(end)
    buckets = {}
    totals = {}
    opening = daily = Decimal(0)
    count = 0
    try:
        with localcontext() as context:
            context.prec = 80
            for record in records:
                if attributed:
                    stamp, value, owner = record
                else:
                    stamp, value = record
                if type(stamp) is not int or not 0 < stamp <= end or type(value) is not str:
                    return None
                amount = Decimal(value)
                if not amount.is_finite():
                    return None
                count += 1
                if stamp < start:
                    opening += amount
                elif amount:
                    hour = stamp // HOUR
                    latest, subtotal = buckets.get(hour,(0,Decimal(0)))
                    buckets[hour] = max(latest,stamp), subtotal + amount
                if stamp >= today:
                    daily += amount
                    if attributed:
                        _credit(totals, owner.get('strategyId'), owner.get('name'), stamp, amount, 1)
            result = dict(observedAtMs=end,openingUsdt=str(opening),dailyNetUsdt=str(daily),settledCount=count,
                        points=[dict(atMs=t,netUsdt=str(v)) for t,v in sorted(buckets.values())])
            if attributed:
                result['contributions'] = _contributions(totals)
            return result
    except (TypeError, ValueError, DecimalException):
        return None


def combine(sources):
    if not sources or any(not source for source in sources):
        return None
    end = max(s['observedAtMs'] for s in sources)
    # A reader can straddle midnight. Recompute the day using the settled buckets.
    rows = ((r['atMs'],r['netUsdt']) for source in sources for r in source['points'])
    result = summarize(rows,end)
    if result is not None:
        with localcontext() as context:
            context.prec = 80
            result['openingUsdt'] = str(sum((Decimal(s['openingUsdt']) for s in sources),Decimal(result['openingUsdt'])))
            today = [s for s in sources if s['observedAtMs'] >= _day_start(end)]
            if all(isinstance(s.get('contributions'),list) for s in today):
                totals = {}
                for source in today:
                    for row in source['contributions']:
                        _credit(totals, row['strategyId'], row['name'], row['lastAtMs'], Decimal(row['netUsdt']), row['settledCount'])
                result['contributions'] = _contributions(totals)
        result['settledCount'] = sum(s['settledCount'] for s in sources)
    return result
