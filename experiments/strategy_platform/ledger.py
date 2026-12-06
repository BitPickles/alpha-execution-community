"""Platform accounting and reservations over confirmed execution facts."""
from copy import deepcopy
from decimal import Decimal

from experiments.two_leg.market import decimal as D

ZERO = Decimal(0)
ONE = Decimal(1)
ORDER_LIMIT = Decimal(200)


class Rejected(ValueError):
    """A structured business or safety rejection."""


def scope(market):
    return '|'.join(market[name] for name in ('venue', 'account', 'instrument', 'product'))


DIRECTIONAL = dict(venue='synthetic', account='sim-directional', instrument='BTC/USDT', product='PERP')
PAIRED = (
    dict(venue='binance', account='sim-a', instrument='BTC/USDT', product='SPOT'),
    dict(venue='bitget', account='sim-b', instrument='BTC/USDT', product='PERP'),
)
INVENTORY = (
    dict(venue='bitget', account='sim-bitget', instrument='OPENAI-BG/USDT', product='SPOT'),
    dict(venue='gate', account='sim-gate', instrument='OPENAI-GT/USDT', product='SPOT'),
)


def _account(market, cash, inventory, mark):
    return {**market, 'id': scope(market), 'quote': str(cash), 'initial_quote': str(cash),
            'inventory': str(inventory), 'initial_inventory': str(inventory), 'net_qty': '0',
            'inventory_average': str(mark) if inventory else '0',
            'mark': str(mark), 'locked_quote': '0', 'locked_base': '0', 'reported_at': None}


def initial_accounts():
    rows = (
        _account(DIRECTIONAL, 1000, 0, 100),
        _account(PAIRED[0], 10000, 1, 50000),
        _account(PAIRED[1], 10000, 0, 50800),
        _account(INVENTORY[0], 450, 0, 90),
        dict(_account(INVENTORY[1], 450, 3, 105), inventory_average='100'),
    )
    return {account['id']: account for account in rows}


def event(state, now, kind, reason, *, instance=None, group=None, order=None, **data):
    row = dict(id=f"evt-{len(state['events']) + 1}", at=now, type=kind, reason=reason, rule_version='offline-v1',
               actor=data.pop('actor', 'gateway'), instance_id=instance['id'] if instance else None,
               version=instance['version'] if instance else None, group_id=group, order_id=order, **data)
    state['events'].append(row)
    return row


def _position(state, instance, account):
    positions = state['positions'].setdefault(instance['id'], {})
    return positions.setdefault(account['id'], dict(qty='0', average='0', realized_pnl='0'))


def owned(state, instance, account):
    return D(state['positions'].get(instance['id'], {}).get(account['id'], {}).get('qty', '0'))


def _book_delta(position, amount, price):
    before = D(position['qty'])
    basis = D(position['average'])
    after = before + amount
    realized = ZERO
    if before and before * amount < 0:
        closed = min(abs(before), abs(amount))
        realized = closed * (price - basis) * (ONE if before > 0 else -ONE)
        basis = ZERO if after == 0 else price if before * after < 0 else basis
    elif amount:
        basis = (abs(before) * basis + abs(amount) * price) / abs(after)
    position.update(qty=str(after), average=str(basis), realized_pnl=str(D(position['realized_pnl']) + realized))
    return realized


def available(state, account_id):
    account = state['accounts'][account_id]
    reservations = [row for row in state['reservations'].values() if row['account_id'] == account_id]
    margin = abs(D(account['net_qty'])) * D(account['mark']) if account['product'] == 'PERP' else ZERO
    quote = D(account['quote']) - D(account['locked_quote']) - margin - sum((D(r['quote']) for r in reservations), ZERO)
    base = D(account['inventory']) - D(account['locked_base']) - sum((D(r['base']) for r in reservations), ZERO)
    return max(quote, ZERO), max(base, ZERO)


def exposure(state, instance):
    return sum((abs(D(position['qty'])) * D(state['accounts'][key]['mark'])
                for key, position in state['positions'].get(instance['id'], {}).items()), ZERO)


def _fee_buffer(notional):
    # The local fixture charges 5 BP. Reserve twice that rate.
    return notional * Decimal('.001')


def reserve(state, instance, account_id, command, *, group, reducing=False):
    oid = command['id']
    if oid in state['orders'] or oid in state['reservations']:
        raise Rejected('订单标识已存在')
    account = state['accounts'][account_id]
    qty, limit = D(command['quantity']), D(command['limit_price'])
    if command['side'] not in ('BUY', 'SELL') or qty <= 0 or limit <= 0:
        raise Rejected('委托数量、方向或限价无效')
    value = qty * max(limit, D(command.get('notional_guard_price', limit)))
    if value > min(ORDER_LIMIT, D(instance.get('max_order_usdt', ORDER_LIMIT))):
        raise Rejected('超出单笔风险限额')
    all_reserves = sum((D(row['risk']) for row in state['reservations'].values()
                        if row['instance_id'] == instance['id']), ZERO)
    if not reducing and exposure(state, instance) + all_reserves + value > D(instance['budget_usdt']):
        raise Rejected('策略预算不足')
    if account['product'] == 'PERP' and not reducing:
        after = abs(D(account['net_qty'])) * D(account['mark']) + value
        if after > D(account['quote']):
            raise Rejected('预存权益不足，不能超过 1 倍杠杆')
    quote = _fee_buffer(value)
    base = ZERO
    if account['product'] == 'SPOT':
        if command['side'] == 'BUY':
            quote += value
        else:
            base = qty
    elif not reducing:
        quote += value
    cash, free_base = available(state, account_id)
    if quote > cash or base > free_base:
        raise Rejected('账户可用余额或可卖库存不足')
    for key, positions in state['positions'].items():
        if key != instance['id'] and account_id in positions and D(positions[account_id]['qty']):
            raise Rejected('同一账户标的仍有另一实例的归属仓位')
    state['reservations'][oid] = dict(instance_id=instance['id'], account_id=account_id, group_id=group,
                                      quote=str(quote), base=str(base), risk='0' if reducing else str(value))
    state['orders'][oid] = dict(command, account_id=account_id, instance_id=instance['id'],
                                group_id=group, status='PENDING', venue_order_id=None,
                                filled_qty='0', reducing=reducing)


def _entry(state, key, *, instance, account, group, order, kind, amount, currency, now, **data):
    row = dict(id=key, type=kind, instance_id=instance['id'], account_id=account['id'], group_id=group,
               order_id=order, version=instance['version'], amount=None if amount is None else str(amount),
               currency=currency, at=now, **data)
    old = state['ledger'].get(key)
    if old is not None and old != row:
        raise Rejected('账本事件冲突')
    state['ledger'][key] = row


def apply_fill(state, order, raw, now):
    account = state['accounts'][order['account_id']]
    instance = state['instances'][order['instance_id']]
    oid, trade_id = order['id'], raw['trade_id']
    if not isinstance(trade_id, str) or not trade_id or raw['order_id'] != oid:
        raise Rejected('成交身份不匹配')
    key = f"{account['id']}:{trade_id}"
    qty, price = D(raw['qty']), D(raw['price'])
    fee = None if raw.get('fee') is None else D(raw['fee'])
    fact = dict(raw, id=key, instance_id=instance['id'], group_id=order['group_id'],
                account_id=account['id'], qty=str(qty), price=str(price),
                fee=None if fee is None else str(fee), version=instance['version'])
    prior = state['fills'].get(key)
    if prior is not None:
        if prior != fact:
            raise Rejected('重复成交身份对应不同经济事实')
        return ZERO
    sign = ONE if order['side'] == 'BUY' else -ONE
    if qty <= 0 or price <= 0 or sign * (price - D(order['limit_price'])) > 0:
        raise Rejected('原生回执超出意图的数量或限价保护')
    cumulative = D(order['filled_qty']) + qty
    if cumulative > D(order['quantity']):
        raise Rejected('累计成交超过原委托数量')
    delta = sign * qty
    before = D(account['net_qty'])
    if order['reducing'] and (abs(before + delta) > abs(before) or before * (before + delta) < 0):
        raise Rejected('减仓回报超出已确认的仓位')
    position = _position(state, instance, account)
    realized = _book_delta(position, delta, price)
    account['net_qty'] = str(before + delta)
    account['reported_at'] = now
    cash = D(account['quote'])
    if account['product'] == 'SPOT':
        prior_inventory, basis = D(account['inventory']), D(account['inventory_average'])
        inventory = prior_inventory + delta
        if inventory < 0:
            raise Rejected('现货成交超过独立库存')
        # Spot accounting follows the asset actually in custody. A sale from
        # opening stock is realized once, independently of its attribution delta.
        realized = qty * (price - basis) if delta < 0 else ZERO
        if delta > 0:
            basis = (prior_inventory * basis + qty * price) / inventory
        account.update(inventory=str(inventory), inventory_average=str(basis if inventory else ZERO))
        cash -= delta * price
    else:
        cash += realized
    fee_currency = raw.get('fee_currency')
    if fee is not None and fee_currency == 'USDT':
        cash -= fee
    elif fee is not None and fee_currency == account['instrument'].split('/')[0] and account['product'] == 'SPOT':
        account['inventory'] = str(D(account['inventory']) - fee)
        if D(account['inventory']) < 0:
            raise Rejected('资产币手续费超出库存')
    if cash < 0:
        raise Rejected('回执与预存资金不相容')
    account['quote'] = str(cash)
    order['filled_qty'] = str(cumulative)
    state['fills'][key] = fact
    args = dict(instance=instance, account=account, group=order['group_id'], order=oid, now=now)
    _entry(state, 'fill:' + key, **args, kind='FILL', amount=qty * price, currency='USDT', side=order['side'])
    _entry(state, 'fee:' + key, **args, kind='FEE', amount=fee, currency=fee_currency, liquidity=raw.get('liquidity'))
    if realized:
        _entry(state, 'pnl:' + key, **args, kind='REALIZED_PNL', amount=realized, currency='USDT')
    event(state, now, 'FILL', '确认原生或离线权威成交', instance=instance, group=order['group_id'],
          order=oid, fill_id=key)
    return qty


def settle(state, order_id, receipt, now):
    order = state['orders'][order_id]
    if receipt['order_id'] != order_id or receipt['status'] not in ('FILLED', 'CANCELED', 'EXPIRED', 'REJECTED', 'DENIED', 'ABSENT'):
        raise Rejected('缺少匹配的原生终态')
    if order.get('receipt') is not None:
        if order['receipt'] != receipt:
            raise Rejected('终态回执发生冲突')
        return ZERO
    if receipt['status'] == 'ABSENT' and receipt['fills']:
        raise Rejected('缺席订单不能包含成交')
    traded = sum((apply_fill(state, order, fill, now) for fill in receipt['fills']), ZERO)
    if receipt['status'] == 'FILLED' and D(order['filled_qty']) != D(order['quantity']):
        raise Rejected('全成终态与累计成交不符')
    if receipt['status'] in ('FILLED', 'CANCELED', 'EXPIRED') and not receipt.get('venue_order_id'):
        raise Rejected('原生终态缺少订单编号')
    order.update(status=receipt['status'], venue_order_id=receipt.get('venue_order_id'), receipt=deepcopy(receipt))
    state['reservations'].pop(order_id, None)
    return traded


def cashflow(state, *, flow_id, instance, account_id, kind, amount, currency, now, group=None):
    if kind not in ('FUNDING_ACTUAL', 'FUNDING_PREDICTED', 'BORROW', 'OTHER_COST'):
        raise Rejected('未知现金流类型')
    account = state['accounts'][account_id]
    if account_id not in state['positions'].get(instance['id'], {}):
        raise Rejected('现金流缺少策略归属')
    amount = None if amount is None else D(amount)
    key = f'{account_id}:{kind}:{flow_id}'
    prior = state['ledger'].get(key)
    if prior is not None:
        same = (prior['instance_id'] == instance['id'] and prior['currency'] == currency
                and prior['amount'] == (None if amount is None else str(amount)))
        if not same:
            raise Rejected('重复现金流与原记账事实不一致')
        return
    _entry(state, key, instance=instance, account=account, group=group, order=None,
           kind=kind, amount=amount, currency=currency, now=now)
    if kind != 'FUNDING_PREDICTED' and amount is not None and currency == 'USDT':
        account['quote'] = str(D(account['quote']) + amount)


def reconcile_account(state, account):
    """Independently project fixture funds from initial balances and facts."""
    cash = D(account['initial_quote'])
    stock = D(account['initial_inventory'])
    position = ZERO
    spot = account['product'] == 'SPOT'
    base = account['instrument'].split('/')[0]
    for fact in state['fills'].values():
        if fact['account_id'] != account['id']:
            continue
        order = state['orders'].get(fact['order_id'])
        if order is None or order['account_id'] != account['id']:
            raise Rejected('账本存在缺少同账户原订单的成交')
        delta = D(fact['qty']) * (ONE if order['side'] == 'BUY' else -ONE)
        position += delta
        if spot:
            cash -= delta * D(fact['price'])
            stock += delta
            if fact['fee'] is not None and fact.get('fee_currency') == base:
                stock -= D(fact['fee'])
        if fact['fee'] is not None and fact.get('fee_currency') == 'USDT':
            cash -= D(fact['fee'])
    cash_kinds = {'FUNDING_ACTUAL', 'BORROW', 'OTHER_COST'}
    if not spot:
        cash_kinds.add('REALIZED_PNL')
    for row in state['ledger'].values():
        if row['account_id'] == account['id'] and row['type'] in cash_kinds and row['currency'] == 'USDT':
            if row['amount'] is not None:
                cash += D(row['amount'])
    attributed = sum((D(positions[account['id']]['qty']) for positions in state['positions'].values()
                      if account['id'] in positions), ZERO)
    if (cash, stock, position, attributed) != (D(account['quote']), D(account['inventory']),
                                              D(account['net_qty']), D(account['net_qty'])):
        raise Rejected('离线账户现金、库存或归属仓位与逐笔账本不一致')


def metrics(state, instance):
    rows = [row for row in state['ledger'].values() if row['instance_id'] == instance['id']]

    def totals(kind, absent=None):
        selected = [r for r in rows if r['type'] == kind]
        if not selected or any(r['amount'] is None or r['currency'] != 'USDT' for r in selected):
            return absent
        return str(sum((D(r['amount']) for r in selected), ZERO))

    positions = state['positions'].get(instance['id'], {})
    price_pnl = ZERO
    complete = bool(positions)
    for account_id, pos in positions.items():
        qty = D(pos['qty'])
        mark = state['accounts'][account_id]['mark']
        if mark is None or (qty and state['market_scenario'] in ('stale', 'disconnect', 'incomparable')):
            complete = False
        else:
            price_pnl += qty * (D(mark) - D(pos['average']))
    return dict(realized_pnl=totals('REALIZED_PNL', '0'), unrealized_pnl=str(price_pnl) if complete else None,
                fees=totals('FEE'), actual_funding=totals('FUNDING_ACTUAL'),
                predicted_funding=totals('FUNDING_PREDICTED'), exposure_usdt=str(exposure(state, instance)))
