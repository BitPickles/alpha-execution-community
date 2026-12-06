"""A source-bound view of an active group's recorded native intents and fill events."""
from decimal import Decimal, localcontext
import re
from threading import Lock, Thread
from time import monotonic, time_ns

SOURCE = 'M4_PRODUCTION_NATIVE_LEDGER'
MARKETS = {'gate': 'OPENAI_USDT', 'bitget': 'PREOPAIUSDT'}
ORDER_WINDOW = 40  # c06 DashboardLedger's whole-production projection window.
FILL_LIMIT = 128
QUANTITY = re.compile(r'[0-9]{1,20}(?:\.[0-9]{1,20})?')
SETTLED_OUTCOMES = {'PAIRED', 'BITGET_COVERED', 'FIRST_VENUE_CLOSED', 'VERIFIED_ZERO_FILL', 'NEVER_DISPATCHED', 'OWNER_RETAINED'}


def _stamp(value, latest):
    return type(value) is int and 0 < value <= latest


def _amount(value, *, zero=False):
    return (isinstance(value, str) and QUANTITY.fullmatch(value)
            and (Decimal(value) >= 0 if zero else Decimal(value) > 0))


def _alias(value, kind):
    return isinstance(value, str) and re.fullmatch(kind + '-[0-9a-f]{20}', value)


def _fill_rows(order, observed, remaining):
    fills, filled = order.get('fills'), order.get('filledQty')
    if not isinstance(fills, list) or len(fills) > 100_000:
        return None, []
    if not order['attempted']:
        return (0, []) if not fills and filled is None else (None, [])
    if not _amount(filled, zero=True):
        return None, []
    events, seen = [], set()
    with localcontext() as ctx:
        ctx.prec = 60
        total = Decimal(0)
        for row in fills:
            if (not isinstance(row, dict) or not _alias(row.get('id'), 'fill') or row['id'] in seen
                    or not _stamp(row.get('atMs'), observed + 1500)
                    or not _amount(row.get('qty')) or not _amount(row.get('price'))):
                return None, []
            seen.add(row['id'])
            events.append(dict(atMs=row['atMs'], quantity=row['qty']))
            total += Decimal(row['qty'])
        if total != Decimal(filled) or total > Decimal(order['quantity']) or total and not order.get('exchangeId'):
            return None, []
    events.sort(key=lambda event: event['atMs'])
    return len(events), events[-remaining:] if remaining else []


def _native_group_records(ledger, scope, observed, *, settled):
    if (not scope or not isinstance(ledger, dict) or ledger.get('sourceRevision') != scope[1]
            or 'source' in ledger and ledger['source'] != 'M4_PROTECTED_NATIVE_DASHBOARD'):
        return None
    data = ledger.get('production')
    if not isinstance(data, dict):
        return None
    raw, groups, total = data.get('orders'), data.get('groups'), data.get('totalOrders')
    if (not isinstance(raw, list) or not 0 < len(raw) <= ORDER_WINDOW or not isinstance(groups, list)
            or len(groups) > ORDER_WINDOW or type(total) is not int or not len(raw) <= total < 2**53
            or not all(isinstance(row, dict) for row in [*groups, *raw])):
        return None
    matched = [group for group in groups if group.get('id') == scope[0]]
    if len(matched) != 1 or not _stamp(matched[0].get('atMs'), observed + 1500):
        return None
    group = matched[0]
    if settled:
        # Only the current workspace's native completion receipt can describe a closed group.
        if (ledger.get('source') != 'M4_PROTECTED_NATIVE_DASHBOARD' or ledger.get('ledgerScope') != 'CURRENT_WORKSPACE'
                or not isinstance(group.get('status'), str) or group['status'] not in SETTLED_OUTCOMES):
            return None
    else:
        active = [row for row in groups if row.get('status') == 'RECOVERY_REQUIRED']
        if active != matched or group.get('realizedPnlUsdt') is not None:
            return None
    coverage = 'ALL_RECORDED' if total == len(raw) else 'RECENT_WINDOW'
    orders, seen, remaining = [], set(), FILL_LIMIT
    for row in raw:  # DashboardLedger emits the newest intents first.
        if row.get('groupId') != scope[0]:
            continue
        venue, identifier = row.get('venue'), row.get('id')
        if not _alias(identifier, 'ord') or identifier in seen:
            return None
        seen.add(identifier)
        linked = row.get('exchangeId')
        if (not isinstance(venue, str) or venue not in MARKETS or row.get('instrument') != MARKETS[venue]
                or row.get('side') not in ('BUY', 'SELL') or not _stamp(row.get('atMs'), observed + 1500)
                or type(row.get('attempted')) is not bool or not _amount(row.get('quantity'))
                or 'exchangeId' not in row or linked is not None and not _alias(linked, 'venue')
                or not row['attempted'] and linked is not None):
            coverage = 'PARTIAL'
            continue
        count, fills = _fill_rows(row, observed, remaining)
        orders.append(dict(venue=venue, side=row['side'], createdAtMs=row['atMs'], quantity=row['quantity'],
                           dispatchAttempted=row['attempted'], venueOrderLinked=linked is not None,
                           recordedFillCount=count, fills=fills))
        remaining -= len(fills)
    if not orders:
        return None
    return dict(source=SOURCE, group=scope[0], sourceRevision=scope[1], observedAtMs=observed,
                orderCoverage=coverage, orders=orders)


def native_group_records(ledger, scope, observed):
    """Require a single active group in the native dashboard projection."""
    return _native_group_records(ledger, scope, observed, settled=False)


def settled_group_records(ledger, group, revision, observed):
    rows = _native_group_records(ledger, (group, revision), observed, settled=True)
    if rows is None:
        return None
    receipt = next(row for row in ledger['production']['groups'] if row.get('id') == group)
    return dict(outcome=receipt['status'], settledAtMs=receipt['atMs'], groupLedger=rows)


def public_group_records(raw, scope, *, now_ms=None):
    """Rebuild the same allowlist at each transport boundary, including legacy file inputs."""
    now = time_ns() // 1_000_000 if now_ms is None else now_ms
    if (not scope or not isinstance(raw, dict) or raw.get('source') != SOURCE or raw.get('group') != scope[0]
            or raw.get('sourceRevision') != scope[1] or not _stamp(raw.get('observedAtMs'), now + 1500)
            or raw.get('orderCoverage') not in ('ALL_RECORDED', 'RECENT_WINDOW', 'PARTIAL')):
        return None
    rows, observed = raw.get('orders'), raw['observedAtMs']
    if not isinstance(rows, list) or not 0 < len(rows) <= ORDER_WINDOW:
        return None
    orders, remaining = [], FILL_LIMIT
    for row in rows:
        if (not isinstance(row, dict) or row.get('venue') not in ('bitget', 'gate')
                or row.get('side') not in ('BUY', 'SELL') or not _stamp(row.get('createdAtMs'), observed + 1500)
                or not _amount(row.get('quantity')) or type(row.get('dispatchAttempted')) is not bool
                or type(row.get('venueOrderLinked')) is not bool or not row['dispatchAttempted'] and row['venueOrderLinked']):
            return None
        count, fills = row.get('recordedFillCount'), row.get('fills')
        if (not isinstance(fills, list) or len(fills) > remaining or count is None and fills
                or count is not None and (type(count) is not int or not len(fills) <= count <= 100_000)
                or count and not row['venueOrderLinked']):
            return None
        safe = []
        for fill in fills:
            if (not isinstance(fill, dict) or not _stamp(fill.get('atMs'), observed + 1500)
                    or not _amount(fill.get('quantity'))):
                return None
            safe.append(dict(atMs=fill['atMs'], quantity=fill['quantity']))
        with localcontext() as ctx:
            ctx.prec = 60
            if sum((Decimal(fill['quantity']) for fill in safe), Decimal(0)) > Decimal(row['quantity']):
                return None
        orders.append(dict(venue=row['venue'], side=row['side'], createdAtMs=row['createdAtMs'],
                           quantity=row['quantity'], dispatchAttempted=row['dispatchAttempted'],
                           venueOrderLinked=row['venueOrderLinked'], recordedFillCount=count, fills=safe))
        remaining -= len(safe)
    return dict(source=SOURCE, group=scope[0], sourceRevision=scope[1], observedAtMs=observed,
                orderCoverage=raw['orderCoverage'], orders=orders)


class DeviceGroupLedger:
    """One asynchronous local read per interval across devices. A group switch discards in-flight results."""
    def __init__(self, read, *, clock=monotonic):
        self.read = read
        self.clock = clock
        self.lock = Lock()
        self.scope = self.value = self.thread = None
        self.next_read = self.last_read = 0
        self.generation = 0
        self.closed = False

    def latest(self, status):
        from .m4_read_observation import receipt_scope

        scope = receipt_scope(status)
        with self.lock:
            if self.scope != scope:
                self.scope, self.value = scope, None
                self.generation += 1
            if not scope or self.closed:
                return None
            now = self.clock()
            if self.thread is None and now >= self.next_read:
                self.thread = Thread(target=self._refresh, args=(scope, self.generation),
                                     name='m4-active-group-ledger', daemon=True)
                self.thread.start()
            return self.value if now - self.last_read < 15 else None

    def _refresh(self, scope, generation):
        result = None
        try:
            result = self.read(scope)
        except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RuntimeError, SystemExit):
            pass
        finally:
            with self.lock:
                now = self.clock()
                if not self.closed and generation == self.generation:
                    self.value, self.last_read = result, now
                self.next_read, self.thread = now + (6 if result else 30), None

    def close(self):
        with self.lock:
            self.closed = True
            self.value = None
            thread = self.thread
        if thread is not None:
            thread.join(timeout=5)
