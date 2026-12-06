"""Read one source-bound group without returning other groups or a strategy-wide fill history."""
from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import re
from threading import Lock
from time import monotonic, time_ns

from .m4_group_ledger import MARKETS, ORDER_WINDOW, QUANTITY, SETTLED_OUTCOMES, public_group_records, settled_group_records
from .m4_original_reads import GROUP, REVISION


DISPATCH_BLOCKERS = frozenset((
    'PRODUCTION_REMAINDER_CONFIRMATION_EXPIRED', 'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED',
    'PRODUCTION_FINAL_BOOK_EXPIRED', 'PRODUCTION_RECOVERY_BUY_ACCOUNT_EXPIRED', 'FEE_MARK_EXPIRED',
    'PRODUCTION_HEDGE_REVIEW_CHANGED',
))


def _positive_amount(value):
    return isinstance(value, str) and QUANTITY.fullmatch(value) and Decimal(value) > 0


def _unfillable(data, terms, basis):
    """Recheck the original fills, signed base fees, exposure and exact lot bounds when projecting twice."""
    pending = data.get('unfinishedPair') or {}
    if pending.get('state') != 'RECOVERY_REQUIRED' or pending.get('group') != basis['group']:
        return None
    if (pending.get('buy',basis['venue'])!=basis['venue']
            or pending.get('sell') not in (None, 'gate' if basis['venue']=='bitget' else 'bitget')):
        return None
    accounts = data.get('accounts')
    if (data.get('balanceMismatch') or data.get('orders')!=0 or not isinstance(accounts,dict)
            or not all(accounts.get(venue)=='已核对' for venue in MARKETS)):
        return None
    fields = {name:terms.get(name) for name in ('firstFilled','secondFilled','netRemaining','limit','originalBuyCap',
                                                 'originalRemainingCap','netBuyFactor','quantityGrid')}
    if not all(_positive_amount(value) for value in fields.values()):
        return None
    for name in ('sellBaseFee','buyBaseFee'):
        value = terms.get(name)
        if not isinstance(value,str) or not QUANTITY.fullmatch(value.removeprefix('-')):
            return None
        fields[name] = value
    exposure = data.get('exposureQuantity')
    if not isinstance(exposure,str) or not exposure.startswith('-') or not QUANTITY.fullmatch(exposure[1:]):
        return None
    qty = {key:Fraction(value) for key,value in fields.items()}
    first, second, net = qty['firstFilled'],qty['secondFilled'],qty['netRemaining']
    cap, factor, grid = qty['originalRemainingCap'],qty['netBuyFactor'],qty['quantityGrid']
    over_cap, off_grid = net>cap*factor,(net/(grid*factor)).denominator!=1
    confirmed = pending.get('confirmedFirstFill')
    if (not _positive_amount(confirmed) or Fraction(confirmed)!=first
            or factor>1 or not (over_cap or off_grid) or net!=-Fraction(exposure)
            or net!=first-second+qty['sellBaseFee']+qty['buyBaseFee']
            or qty['originalBuyCap']!=cap+second or qty['quantityGrid']!=Fraction(1,10_000)):
        return None
    return dict(basis,**fields,aboveOriginalCap=over_cap,offQuantityGrid=off_grid)


def remainder_diagnostic(data, scope):
    """Keep a proposal, a stopped local attempt, or the original's pending receipt bound to its group."""
    if not scope:
        return None
    native = (data.get('operator') or {}).get('recovery') or {}
    if native.get('group') != scope[0]:
        return None
    view = native.get('remainder')
    blocker = None
    if isinstance(view, dict):
        if (view.get('group'), view.get('sourceRevision')) != scope:
            return None
        terms, state = view, view.get('state')
        previous = view.get('previousDispatch')
        if isinstance(previous, dict) and previous.get('state') == 'BLOCKED_BEFORE_TRANSPORT':
            blocker = previous.get('reason')
    else:
        terms = native
        blocker = native.get('remainderDispatchBlocked')
        reviewed = isinstance(native.get('review'), str) and re.fullmatch('[0-9a-f]{64}', native['review'])
        if blocker is not None:
            if (not isinstance(blocker, str) or not blocker or native.get('remainderAttempted') is not True
                    or native.get('remainderSubmitted') is True):
                return None
            state = 'OWNER_REVIEW' if reviewed and native.get('action') == 'CHECK' else 'BLOCKED_BEFORE_TRANSPORT'
        elif native.get('remainderAttempted') is True or native.get('remainderSubmitted') is True:
            state = 'SUBMIT_ATTEMPTED'
        elif native.get('reason') == 'PRODUCTION_REMAINDER_BELOW_MINIMUM':
            state = 'BELOW_MINIMUM'
        elif native.get('reason') == 'PRODUCTION_REMAINDER_NO_EXACT_QUANTITY' and not reviewed:
            state = 'NO_EXACT_QUANTITY'
        elif reviewed:
            state = 'OWNER_REVIEW'
        else:
            return None
    venue = terms.get('venue')
    if not isinstance(venue, str) or venue not in MARKETS or terms.get('symbol') != MARKETS[venue]:
        return None
    basis = dict(group=scope[0], sourceRevision=scope[1], venue=venue, symbol=MARKETS[venue], side='BUY', state=state)
    if blocker is not None:
        if state not in ('OWNER_REVIEW', 'BLOCKED_BEFORE_TRANSPORT') or not isinstance(blocker, str):
            return None
        basis['previousDispatch'] = dict(state='BLOCKED_BEFORE_TRANSPORT',
            reason=blocker if blocker in DISPATCH_BLOCKERS else 'OTHER_PROTECTED_REASON')
    if state == 'BLOCKED_BEFORE_TRANSPORT':
        return basis if blocker and native.get('action') in ('QUERY_ONLY', 'ATTEMPT_CONSUMED', 'REVIEW_REQUIRED') else None
    if state == 'SUBMIT_ATTEMPTED' and native.get('action') in ('QUERY_ONLY', 'ATTEMPT_CONSUMED'):
        filled = terms.get('remainderFilled')
        if filled is not None and (not isinstance(filled, str) or not QUANTITY.fullmatch(filled)):
            return None
        associated = view.get('exchangeReferenceRecorded') if isinstance(view, dict) else native.get('remainderSubmitted') is True
        return dict(basis, remainderFilled=filled, exchangeReferenceRecorded=associated is True)
    if state == 'NO_EXACT_QUANTITY' and native.get('action') == 'REVIEW_REQUIRED':
        return _unfillable(data,terms,basis)
    if (state, native.get('action')) not in (('OWNER_REVIEW', 'CHECK'), ('BELOW_MINIMUM', 'REVIEW_REQUIRED')):
        return None
    amounts = {key: terms.get(key) for key in ('firstFilled', 'secondFilled', 'quantity', 'limit')}
    if not all(_positive_amount(value) for value in amounts.values()):
        return None
    if state == 'BELOW_MINIMUM':
        notional, minimum = terms.get('notionalUsdt'), terms.get('minLegUsdt')
        if not _positive_amount(notional) or not _positive_amount(minimum):
            return None
        with localcontext() as arithmetic:
            arithmetic.prec = 80  # Each wire decimal has at most 40 digits.
            if not Decimal(amounts['quantity'])*Decimal(amounts['limit']) == Decimal(notional) < Decimal(minimum):
                return None
        amounts.update(notionalUsdt=notional, minLegUsdt=minimum)
    return dict(basis, **amounts)


class CompletedGroups:
    """Cache only bounded, public group receipts. Repeated lookups share one local ledger read."""
    def __init__(self, read, *, clock=monotonic):
        self.read = read
        self.clock = clock
        self.lock = Lock()
        self.revision = None
        self.until = 0
        self.records = {}

    def lookup(self, group, revision):
        if not GROUP.fullmatch(group) or not REVISION.fullmatch(revision):
            return None
        with self.lock:
            if self.revision != revision or self.clock() >= self.until:
                self.revision, self.until = revision, self.clock() + 5
                self.records = None
                ledger = self.read()
                received = time_ns() // 1_000_000
                if (not isinstance(ledger, dict) or ledger.get('sourceRevision') != revision
                        or ledger.get('source') != 'M4_PROTECTED_NATIVE_DASHBOARD'
                        or ledger.get('ledgerScope') != 'CURRENT_WORKSPACE' or not isinstance(ledger.get('production'), dict)):
                    return None
                groups = ledger['production'].get('groups')
                if (not isinstance(groups, list) or len(groups) > ORDER_WINDOW or not all(isinstance(row, dict) for row in groups)):
                    return None
                if not isinstance(ledger['production'].get('orders'), list) or type(ledger['production'].get('totalOrders')) is not int:
                    return None
                self.records = {}
                for row in groups:
                    name = row.get('id')
                    if isinstance(name, str) and GROUP.fullmatch(name):
                        self.records[name] = settled_group_records(ledger, name, revision, received)
            if self.records is None:
                return None
            if group in self.records:
                return deepcopy(self.records[group])
            return {'outcome': 'NOT_IN_RECENT_LEDGER'}


def _missing(group, revision, state, message, now):
    return dict(asOf=now, group=group, sourceRevision=revision, recordState=state, recordsScope='GROUP',
                plan=None, orders=None, fills=None, counts=None, nextStep=message,
                ownerAction=dict(kind='OPEN_RECORDS', label='查看本机交易记录', href='#records'))


def group_details(runtime, group, revision, source, task, current_scope, *, now_ms=None):
    """Matched public snapshot for an active group, or that same group's native completion evidence."""
    now = time_ns() // 1_000_000 if now_ms is None else now_ms
    if source['revision'] != revision:
        return _missing(group, revision, 'SOURCE_CHANGED', '本机执行来源已变化，原版本的组记录待核对。', now)
    action = dict(kind='OPEN_GROUP', label='查看本组处理', href='#group/' + group)
    scope = (group, revision)
    progress = task.get('progress') or {}
    if progress.get('group') == group and current_scope != scope:
        return _missing(group, revision, 'UNAVAILABLE', '当前组在计划和恢复记录中的归属待核对。', now)
    if current_scope == scope:
        state = 'ACTIVE_GROUP'
        plan = {name: task.get(name) for name in ('state', 'actor', 'nextStep', 'reason', 'progress', 'reconciled')}
        for name in ('originalReadReceipt', 'originalReadFailure', 'remainder'):
            if (task.get(name) or {}).get('group') == group:
                plan[name] = task[name]
        records = public_group_records(task.get('groupLedger'), scope, now_ms=now)
    else:
        reader = getattr(runtime, 'read_settled_group', None)
        result = reader(group, revision) if reader else None
        if now_ms is None:
            now = time_ns() // 1_000_000
        if not isinstance(result, dict):
            return _missing(group, revision, 'UNAVAILABLE', '当前来源暂未提供所选原组的结算记录。', now)
        if result.get('outcome') == 'NOT_IN_RECENT_LEDGER':
            return _missing(group, revision, 'NOT_IN_RECENT_LEDGER', '近期原生账本未包含此组，可在本机交易记录中核对。', now)
        records = public_group_records(result.get('groupLedger'), scope, now_ms=now)
        stamp = result.get('settledAtMs')
        if (not records or result.get('outcome') not in SETTLED_OUTCOMES or type(stamp) is not int
                or not 0 < stamp <= records['observedAtMs'] + 1500):
            return _missing(group, revision, 'UNAVAILABLE', '所选原组的结算回执暂时无法核对。', now)
        state = 'SETTLED'
        plan = dict(state=result['outcome'], actor='IDLE', settledAtMs=stamp, nextStep='本组已结清，可查阅本组原单与成交记录。')
    orders = records['orders'] if records else None
    fills = [dict(venue=order['venue'], side=order['side'], **fill) for order in orders for fill in order['fills']] if orders else None
    if fills is not None:
        fills.sort(key=lambda fill: fill['atMs'])
    counts = None
    if orders is not None:
        counts = dict(ordersInView=len(orders), fillsInView=len(fills),
                      allRecordedFills=(sum(order['recordedFillCount'] for order in orders)
                                        if records['orderCoverage'] == 'ALL_RECORDED'
                                        and all(order['recordedFillCount'] is not None for order in orders) else None))
    return dict(asOf=now, group=group, sourceRevision=revision, recordsScope='GROUP', recordState=state,
                source={key: source[key] for key in ('label', 'mode', 'quality', 'observedAt', 'executionQuality', 'accountQuality')},
                plan=plan, orders=orders, fills=fills, counts=counts, orderCoverage=records['orderCoverage'] if records else None,
                recordedAtMs=records['observedAtMs'] if records else None, nextStep=plan['nextStep'], ownerAction=action)
