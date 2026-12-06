"""Read-only pagination contract shared by the owner UI and its protected native observer."""
import re
from decimal import Decimal
from heapq import nlargest

SCOPE = re.compile(r'all|ls-[0-9a-f]{32}')
GROUP = re.compile(r'grp-[0-9a-f]{20}')
CURSOR = re.compile(r'([0-9]{1,16})-(grp-[0-9a-f]{20})')
PAGE_SIZE = 25
RECENT_FILL_LIMIT = 12


def recent_fills(rows):
    """Newest confirmed executions across sources, independent of the age of their parent orders."""
    return nlargest(RECENT_FILL_LIMIT, rows, key=lambda row: (row['atMs'],row['id']))


def filled_group(row, fills):
    """Summarize confirmed fills before paging, including earlier fills on the opposite leg."""
    if not fills:
        return None
    legs = {}
    for fill in sorted(fills, key=lambda f:(f['atMs'], f['id'])):
        key = (fill['venue'], fill['instrument'], fill['side'])
        qty, quote = legs.get(key, (Decimal(0), Decimal(0)))
        size = Decimal(fill['qty'])
        legs[key] = qty + size, quote + size * Decimal(fill['price'])
    latest = max(fills, key=lambda f:(f['atMs'], f['id']))
    return dict(groupId=row['id'], strategyId=row.get('strategyId'), name=row.get('name'),
                id=latest['id'], atMs=latest['atMs'], status=row.get('status'),
                realizedPnlUsdt=row.get('realizedPnlUsdt'), evidenceStatus=row.get('evidenceStatus'),
                legs=[dict(venue=v, instrument=i, side=s, qty=format(qty,'f'),
                           price=format(quote / qty,'f') if qty else None) for (v,i,s),(qty,quote) in legs.items()])


def merge_filled_groups(sources):
    if not sources or any(not isinstance(source,list) for source in sources):
        return None
    groups = {}
    for source in sources:
        for group in source:
            if (not isinstance(group,dict) or not isinstance(group.get('groupId'),str) or not GROUP.fullmatch(group['groupId'])
                    or type(group.get('atMs')) is not int or not isinstance(group.get('id'),str)
                    or not isinstance(group.get('legs'),list)):
                return None
            key = group['groupId']
            if key in groups and groups[key] != group:
                return None
            groups[key] = group
    return recent_fills(groups.values())


def history_groups(result):
    if 'recentGroups' in result:
        return result['recentGroups']
    # Older workers expose a limited fill window. Keep confirmed receipts visible and identify its limits.
    fills = merge_fills([result.get('recentFills')])
    if fills is None:
        return None
    parents = {row['id']:row for row in result['rows']}
    grouped = {}
    for fill in fills:
        grouped.setdefault(fill['groupId'],[]).append(fill)
    cards = []
    for key, events in grouped.items():
        parent = parents.get(key,dict(id=key,name=events[0].get('name'),strategyId=events[0].get('strategyId')))
        cards.append(dict(filled_group(parent,events),partialWindow=True))
    return cards


def merge_fills(sources):
    if not sources or any(not isinstance(source,list) for source in sources):
        return None
    unique = {}
    for source in sources:
        for row in source:
            if (not isinstance(row,dict) or not isinstance(row.get('id'),str) or type(row.get('atMs')) is not int
                    or row['atMs']<=0 or row.get('side') not in ('BUY','SELL')
                    or not isinstance(row.get('groupId'),str) or not GROUP.fullmatch(row['groupId'])
                    or any(not isinstance(row.get(key),str) for key in ('venue','instrument','qty','price'))):
                return None
            public = {key:row.get(key) for key in ('id','atMs','groupId','strategyId','name','venue','instrument','side','qty','price')}
            if row['id'] in unique and unique[row['id']] != public:
                return None
            unique[row['id']] = public
    return recent_fills(unique.values())


def arguments(scope, cursor=None, group=None):
    if (not isinstance(scope, str) or not SCOPE.fullmatch(scope)
            or cursor is not None and (not isinstance(cursor, str) or not CURSOR.fullmatch(cursor))
            or group is not None and (not isinstance(group, str) or not GROUP.fullmatch(group))
            or cursor is not None and group is not None):
        raise ValueError('交易记录范围无效。')
    return scope, cursor, group


def path(scope, cursor=None, group=None):
    arguments(scope, cursor, group)
    return scope + ('/before/' + cursor if cursor else '/group/' + group if group else '')


def parse(parts):
    if len(parts) == 1:
        return arguments(parts[0])
    if len(parts) == 3 and parts[1] in ('group','before'):
        return arguments(parts[0], parts[2] if parts[1]=='before' else None, parts[2] if parts[1]=='group' else None)
    raise ValueError('交易记录路径无效。')


def page(rows, cursor=None, limit=PAGE_SIZE, *, more=False):
    def sort_key(row):
        return row['atMs'] or 0, row['id']

    if cursor:
        stamp, key = CURSOR.fullmatch(cursor).groups()
        rows = (r for r in rows if sort_key(r) < (int(stamp),key))
    ordered = sorted(rows,key=sort_key,reverse=True)
    last = sort_key(ordered[limit-1]) if len(ordered)>limit or more and len(ordered)==limit else None
    return dict(rows=ordered[:limit], next=f"{last[0]}-{last[1]}" if last else None)
