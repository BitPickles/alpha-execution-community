"""Owner-granted access to stored watch status, conditions and recent triggers."""
from decimal import Decimal, InvalidOperation
import re

from monitoring.auth import Principal
from monitoring.contracts import Problem, integer


# The workspace watch list is explicitly granted. This internal reader has no
# monitor mutations, notification subscriptions, or market scan operations.
READER = Principal('workspace-market-reader', 'mobile')
CHANGES = {'create', 'watch-pair', 'edit', 'copy', 'pause', 'resume', 'archive'}


def _service(runtime):
    if runtime is None:
        raise Problem('此工作台的市场监控尚未启用。', 503)
    return runtime.monitors


def _summary(row):
    spec, observation = row['spec'], row['observation']
    return dict(id=row['id'], name=spec['name'], version=row['version'], type=spec['type'],
                markets=[leg for leg in (spec['long'], spec['short']) if leg], state=spec['state'],
                observation=observation['status'], checkedAtMs=observation['checked_at'],
                validUntilMs=observation['sample_expires_at'], lastValidAtMs=observation['last_valid_at'],
                href='#watch-detail/' + row['id'])


def cached_monitors(runtime, *, offset=0, limit=30):
    offset = integer(offset, 0, 1500)
    limit = integer(limit, 1, 100)
    found = _service(runtime).list(READER, offset=offset, limit=limit + 1)
    return dict(mode=runtime.mode, source='MONITOR_CACHE', monitors=[_summary(row) for row in found[:limit]],
                nextOffset=offset + limit if len(found) > limit else None)


def _value(sample):
    if type(sample) not in (int, float, str) or len(str(sample)) > 70:
        return None
    try:
        return sample if Decimal(str(sample)).is_finite() else None
    except InvalidOperation:
        return None


def cached_monitor(runtime, id):
    if type(id) is not str or not re.fullmatch('m-[a-f0-9]{32}', id):
        raise Problem('监控编号无效。', 400)
    row = _service(runtime).cached_diagnostics(READER, id)
    spec, obs = row['spec'], row['observation']
    current = row['current'] or {}
    sample = current.get('data') or {}
    current_version = obs['same_version'] and obs['status'] in {'CURRENT', 'UNKNOWN'}
    readings = sample.get('conditions', []) if current_version else []
    conditions = []
    for index, rule in enumerate(spec['conditions']):
        item = {key: rule[key] for key in ('metric', 'op', 'threshold')}
        fact = readings[index] if index < len(readings) else {}
        value = _value(fact.get('value')) if all(fact.get(k) == v for k, v in item.items()) else None
        hit = fact.get('hit') if value is not None and type(fact.get('hit')) is bool else None
        conditions.append(dict(item, value=value, hit=hit))
    matched = sample.get('matched') if current_version and obs['status'] == 'CURRENT' else None
    books = []
    if spec['short']:
        for index, (market_id, side) in enumerate(((spec['long'], 'BUY'), (spec['short'], 'SELL'))):
            legs = sample.get('legs') or []
            leg = legs[index] if current_version and index < len(legs) and legs[index] else {}
            book = leg.get('book') or {} if leg.get('id') == market_id else {}
            quotes = {}
            for key in ('bid', 'ask'):
                point = book.get(key) or {}
                quotes[key] = _value(point.get('value')) if point.get('quality') in {'FRESH','RECEIPT_ONLY'} else None
            books.append(dict(marketId=market_id, side=side, **quotes))
    return dict(mode=runtime.mode, source='MONITOR_CACHE', monitor=_summary(row),
                rule={k: spec[k] for k in ('basis', 'logic', 'consecutive', 'cooldown_minutes', 'active_from', 'active_to', 'recording')},
                conditions=conditions, books=books, spreadBpBeforeFees=_value(sample.get('book_spread_bp')) if current_version else None,
                sampleAtMs=current.get('sample_at') if current_version else None,
                matched=matched if type(matched) is bool else None,
                recentTriggers=[{'atMs': h['at'], 'version': h['version']} for h in row['triggers']],
                recentChanges=[{'atMs': c['at'], 'action': c['action']} for c in row['changes'] if c['action'] in CHANGES])
