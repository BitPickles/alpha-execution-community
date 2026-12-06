"""Durable, manually authorized two-leg plans over the isolated replay venue."""
from dataclasses import replace
from decimal import localcontext
from hashlib import sha256
import json
from pathlib import Path
import re
from time import time
from uuid import uuid4

from . import market, spot_custody
from .accounting import summarize
from .engine import (
    MAX_AGE, TERMINAL_TRANCHE_MAX, Engine, _active_close, _funding_gate, _live, _record,
    _spot_sell_below_minimum, _stop_open,
)
from .model import (
    CAP, GROUP_ACTIONS, GROUP_ID, LEGS, PRIVATE_CAPTURE_SOURCE, VENUES, Account, PlanError, amount,
    direction, exact_fields, parse_plan, parse_rules, reverse, timestamp,
)
from .controlled_venue import DispatchDenied, GuardedReplayVenue
from .replay import books_for
from .store import Store


d = market.decimal
ZERO = d('0')
STEP = d('.00001')
FIXTURE_EQUITY = d('20000')
VENUE_NAMES = {
    'binance': 'Binance', 'bitget': 'Bitget', 'gate': 'Gate',
    'hyperliquid': 'Hyperliquid', 'aster': 'Aster',
}
FUNDING = {
    'binance': (8, '0.0001'), 'bitget': (8, '0.0002'), 'gate': (8, '0.00015'),
    'hyperliquid': (1, '0.00003'), 'aster': (4, '0.00012'),
}
OPEN_TERMS = ('target_usdt', 'tranche_usdt', 'opening', 'expires_at', 'funding_min')
CLOSE_TERMS = ('quantity', 'tranche_usdt', 'closing')
ACTION_LABELS = {'confirm': '确认本次计划', 'pause': '暂停新增子单', 'resume': '恢复条件等待',
                 'cancel': '取消剩余意图，核对原单', 'modify': '修改未执行参数',
                 'take-over': '人工接管本组', 'check-original': '请求核对本组原单',
                 'return-to-system': '请求复核并交回本组'}


def _request(raw, key):
    if key is None:
        return None
    if type(key) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', key):
        raise PlanError('请求标识无效')
    try:
        data = json.dumps(raw, sort_keys=True, separators=(',', ':'), allow_nan=False, ensure_ascii=False)
    except (ValueError, TypeError):
        raise PlanError('计划参数格式无效') from None
    return sha256(data.encode()).hexdigest()


def _prior(requests, key, digest):
    if key is None or key not in requests:
        return None
    saved = requests[key]
    if saved['digest'] != digest:
        raise PlanError('此请求标识已经用于另一份计划')
    return saved['id']


def _rules(raw):
    exact_fields(raw, ('edge_bp', 'floor_bp'))
    return parse_rules(raw)


def _funding_min(raw, legs):
    exact_fields(raw, (), LEGS)
    result = {}
    for leg, threshold in raw.items():
        if legs[leg]['product'] != 'PERP':
            raise PlanError('只有永续腿可设置资金费率条件')
        result[leg] = str(amount(threshold, low=d('-1'), high=d('1')))
    return result


def _positive(value, label):
    value = amount(value)
    if value <= ZERO:
        raise PlanError(f'{label}必须大于零')
    return value


def _open_spec(raw, now):
    exact_fields(raw, ('name', 'legs', 'target_usdt', 'opening'), ('tranche_usdt', 'expires_at', 'funding_min'))
    legs = raw['legs']
    exact_fields(legs, LEGS)
    for info in legs.values():
        exact_fields(info, ('venue', 'account', 'product', 'symbol', 'side'))
        if type(info['venue']) is not str or info['venue'] not in VENUES:
            raise PlanError('请选择 V1 范围内的交易所')
        if info['account'] != 'sim-' + info['venue']:
            raise PlanError('本机试运行只接受当前交易所的隔离模拟账户')
    if legs['A']['venue'] == legs['B']['venue'] or not any(info['product'] == 'PERP' for info in legs.values()):
        raise PlanError('请选择跨所永续–永续或现货–永续组合')
    _rules(raw['opening'])
    funding = _funding_min(raw.get('funding_min', {}), legs)
    spec = {**{k: v for k, v in raw.items() if k != 'funding_min'}, 'kind': 'SPREAD'}
    parse_plan(spec, now, max_tranche=TERMINAL_TRANCHE_MAX)
    return spec, funding


def _closable(plan):
    return max(ZERO, min(d(plan['position_base'][leg]) * direction(plan['legs'][leg]['side']) for leg in LEGS))


def _available_spot(plan, leg, in_exchange):
    reserved = sum((d(order['quantity']) - d(order['filled_qty']) for order in plan['orders'].values()
                    if order['leg'] == leg and order['side'] == 'SELL' and _live(order)), ZERO)
    return max(ZERO, in_exchange - reserved)


def _close_available(plan, custody=None):
    paired = _closable(plan)
    if custody is None:
        leg = spot_custody.spot_leg(plan)
        if leg is None:
            return paired
        custody = spot_custody.balances(plan, leg)
    with localcontext() as context:
        context.prec = market.CALC_PRECISION
        available = min(paired, _available_spot(plan, custody['leg'], d(custody['in_exchange'])))
        step = _quantity_step(plan)
        return market._lot_count(available, step) * step


def _close_quantity(raw, plan, close=None):
    already = ZERO if close is None else max(d(qty) for qty in close['closed_quantity'].values())
    maximum = _close_available(plan) + already
    quantity = maximum if raw is None else _positive(raw, '平仓数量')
    if quantity > maximum and spot_custody.observed_outside(plan) > ZERO:
        raise PlanError(f'所内可用现货不足，当前每腿最多可平 {maximum:f}')
    if quantity <= ZERO or quantity > maximum or quantity < already or quantity % _quantity_step(plan):
        raise PlanError('平仓数量须符合当前双腿可平仓位和共同数量步长')
    return str(quantity)


def _group_for(plan, close):
    if close is not None and plan['terminal']['active_close_id'] != close['id']:
        return None
    group = plan['group']
    return group if group and group['phase'] == ('OPEN' if close is None else 'CLOSE') else None


def _status(plan, close=None):
    intent = plan['terminal']['open'] if close is None else close
    draft = plan['status'] == 'DRAFT' if close is None else close['state'] == 'DRAFT'
    if draft:
        return intent['stop'] or 'DRAFT'
    group = _group_for(plan, close)
    if group is not None:
        if d(group['unpaired_qty']) > ZERO:
            return 'PARTIALLY_HEDGED'
        if any(_live(plan['orders'][key]) for key in group['orders']):
            return 'EXECUTING'
        if group.get('operator_owner') == 'USER':
            return 'PAUSED'
    if close is not None:
        if close['state'] in ('CANCELED', 'HEDGED'):
            return close['state']
        if close['stop']:
            return 'EXECUTING'
        if close['paused'] or plan['risk_halt']:
            return 'PAUSED'
    else:
        if intent['stop']:
            return intent['stop']
        if plan['end_open'] or plan['status'] in ('HOLDING', 'COMPLETE'):
            return 'HEDGED' if any(f['phase'] == 'OPEN' for f in plan['fills']) else 'CANCELED'
        if plan['paused'] or plan['risk_halt']:
            return 'PAUSED'
    return 'WAITING'


def _available(plan, close, *, group_controls=False):
    status = _status(plan, close)
    group = _group_for(plan, close)
    recovery = []
    if group_controls and group:
        if group.get('operator_check_at') is None:
            recovery.append('check-original')
        if group.get('operator_owner') == 'USER':
            recovery.append('return-to-system' if group.get('operator_return_at') is None else 'take-over')
            return recovery
        recovery.append('take-over')
    stopped = plan['terminal']['open']['stop'] if close is None else close['stop']
    if stopped or status in ('HEDGED', 'CANCELED', 'EXPIRED'):
        return recovery
    if status == 'DRAFT':
        return ['confirm', 'modify', 'cancel']
    control = close if close is not None else plan
    if group and group.get('dispatch_denied_order') and control['paused']:
        denied = plan['orders'][group['dispatch_denied_order']]
        if denied['state'] == 'TERMINAL' and not plan['risk_halt']:
            return recovery + ['resume', 'cancel']
        return recovery + ['cancel']
    if status == 'PAUSED':
        actions = ['cancel'] if plan['risk_halt'] else ['resume', 'cancel']
    else:
        actions = ['pause', 'cancel']
    if group is None and not plan['risk_halt']:
        actions.append('modify')
    return recovery + actions


def _paired_terminal_history(plan, close, reconciled_at):
    quantities = {phase: dict.fromkeys(LEGS, ZERO) for phase in ('OPEN', 'CLOSE')}
    final = dict.fromkeys(LEGS, ZERO)
    totals = dict.fromkeys(plan['orders'], ZERO)
    seen = set()
    for fill in plan['fills']:
        key, leg, phase = fill['order_id'], fill['leg'], fill['phase']
        order = plan['orders'][key]
        intent = fill['terminal_plan_id']
        side = plan['legs'][leg]['side']
        original_side = side if phase == 'OPEN' else reverse(side)
        trade = (leg, fill['trade_id'])
        quantity = d(fill['qty'])
        if (trade in seen or not trade[1] or quantity <= ZERO or timestamp(fill['time']) > reconciled_at or
                (order['leg'], order['phase'], order['side'], order['terminal_plan_id']) !=
                (leg, phase, fill['side'], intent) or fill['side'] != original_side or
                (phase == 'OPEN' and intent != plan['id']) or
                (phase == 'CLOSE' and intent not in plan['terminal']['closes'])):
            return False
        seen.add(trade)
        totals[key] += quantity
        quantities[phase][leg] += quantity
        if intent == close['id'] and phase == 'CLOSE':
            final[leg] += quantity

    for key, order in plan['orders'].items():
        filled, size = d(order['filled_qty']), d(order['quantity'])
        venue_order_id = order['venue_order_id']
        if (order['id'] != key or order['state'] != 'TERMINAL' or not ZERO <= filled <= size or
                totals[key] != filled or (filled and (not isinstance(venue_order_id, str) or not venue_order_id))):
            return False

    opened, closed = quantities['OPEN'], quantities['CLOSE']
    return (opened['A'] == opened['B'] > ZERO and opened == closed and
            all(final[leg] == d(close['closed_quantity'][leg]) == d(close['quantity']) > ZERO for leg in LEGS))


def _historical_completion(plan, close):
    if close['state'] != 'HEDGED' or plan['status'] != 'COMPLETE':
        return None
    unknown = dict(status='UNKNOWN', completed_at=None, reconciled_at=None)
    try:
        completed_at = timestamp(close['finished_at'])
        if any(row['state'] == 'HEDGED' and timestamp(row['finished_at']) > completed_at
               for row in plan['terminal']['closes'].values()):
            return None
        if (plan['group'] is not None or plan['terminal']['active_close_id'] is not None or
                any(d(plan['position_base'][leg]) != ZERO for leg in LEGS)):
            return unknown
        if 'completion_reconciled_at' in close:
            reconciled_at = timestamp(close['completion_reconciled_at'])
        else:
            # Older ledgers retain the successful completion snapshot unless it has since been superseded.
            if plan['needs_sync'] or not plan['sync_instance']:
                return unknown
            reconciled_at = timestamp(plan['sync_at'])
            if plan['sync_floor'] is not None and reconciled_at <= timestamp(plan['sync_floor']):
                return unknown
        if not (timestamp(close['confirmed_at']) <= reconciled_at <= completed_at and
                completed_at - reconciled_at <= MAX_AGE):
            return unknown
        with localcontext() as context:
            context.prec = market.CALC_PRECISION
            if not _paired_terminal_history(plan, close, reconciled_at):
                return unknown
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return unknown
    return dict(status='VERIFIED', completed_at=completed_at, reconciled_at=reconciled_at)


def _project(plan, engine, now, close=None, *, detail=False):
    intent = plan['terminal']['open'] if close is None else close
    key = plan['id'] if close is None else close['id']
    status = _status(plan, close)
    legs = plan['legs'] if close is None else {leg: {**info, 'side': reverse(info['side'])}
                                             for leg, info in plan['legs'].items()}
    reason = intent.get('stop_reason') or (intent.get('reason') if close else None)
    if close is None or plan['phase'] == 'CLOSE':
        reason = plan['reason'] if status in ('PARTIALLY_HEDGED', 'EXECUTING') else reason or plan['reason']
    if close is not None and plan['phase'] == 'OPEN' and status == 'WAITING':
        reason = '等待原开仓计划完成对账及配平'
    result = dict(id=key, name=plan['name'] if close is None else plan['name'] + ' · 平仓',
                  phase='OPEN' if close is None else 'CLOSE', position_id=plan['id'], legs=legs,
                  status=status, reason=reason, revision=intent['revision'], created_at=intent['created_at'],
                  confirmed_at=plan['confirmed_at'] if close is None else close['confirmed_at'],
                  available_actions=_available(plan, close, group_controls=engine.reconciliation_source == 'OFFLINE_REPLAY'),
                  reconciled=engine._fresh(plan, now))
    result['market_source'] = plan['terminal'].get('market_source', market.OFFLINE_DEMO)
    group = _group_for(plan, close)
    if group is not None:
        result['group_progress'] = dict(
            id=group['id'], first_leg=group['first'], first_qty=group['first_qty'],
            hedged_qty=group['hedged_qty'], unpaired_qty=group['unpaired_qty'],
            unpaired_since=group['unpaired_since'], owner=group.get('operator_owner', 'SYSTEM'),
            checking=group.get('operator_check_at') is not None, returning=group.get('operator_return_at') is not None,
            review=bool(group.get('alerted') or plan['risk_halt']),
        )
    if close is None:
        result.update({name: plan[name] for name in OPEN_TERMS if name != 'funding_min'})
        result.update(funding_min=intent['funding_min'], used_open_usdt=plan['terminal']['used_open_usdt'],
                      matched_open_usdt=plan['matched_open_usdt'])
    else:
        result.update({name: close[name] for name in CLOSE_TERMS})
        result.update(closed_quantity=close['closed_quantity'], finished_at=close['finished_at'])
    if detail:
        result['orders'] = [order for order in plan['orders'].values() if order.get('terminal_plan_id') == key]
        result['fills'] = [fill for fill in plan['fills'] if fill.get('terminal_plan_id') == key]
        result['group'] = group
        if group is not None:
            result['recovery'] = dict(group_id=group['id'], owner=group.get('operator_owner', 'SYSTEM'),
                                      checking=group.get('operator_check_at') is not None,
                                      returning=group.get('operator_return_at') is not None,
                                      checked_at=group.get('operator_checked_at'),
                                      reconciled_at=plan['sync_at'] if result['reconciled'] else None)
        if close is not None:
            result['historical_completion'] = _historical_completion(plan, close)
    return result


def _position_progress(plan):
    if not plan['fills']:
        return None
    quantities = {phase: dict.fromkeys(LEGS, ZERO) for phase in ('OPEN', 'CLOSE')}
    for fact in plan['fills']:
        quantities[fact['phase']][fact['leg']] += d(fact['qty'])
    return dict(opened=str(min(quantities['OPEN'].values())),
                closed=str(min(quantities['CLOSE'].values())), remaining=str(_closable(plan)))


def _position(plan, progress=None, *, detail=False):
    if not any(d(qty) for qty in plan['position_base'].values()):
        return None
    active = plan['terminal']['active_close_id']
    quantity = _closable(plan)
    step = _quantity_step(plan)
    spot_leg = spot_custody.spot_leg(plan)
    custody = spot_custody.balances(plan, spot_leg, detail=detail) if spot_leg else None
    available = _close_available(plan, custody)
    result = dict(id=plan['id'], name=plan['name'], legs=plan['legs'], quantity=str(quantity),
                  position_base=plan['position_base'], active_close_id=active, can_close=available >= step and active is None,
                  quantity_step=str(step), progress=progress if progress is not None else _position_progress(plan))
    if custody is not None:
        in_exchange = d(custody['in_exchange'])
        custody['available'] = format(_available_spot(plan, spot_leg, in_exchange), 'f')
        custody['full_close_missing'] = format(max(ZERO, quantity - in_exchange), 'f')
        result.update(close_available_quantity=format(available, 'f'), spot_custody=custody)
    return result


def _spot_movement_allowed(plan, tape):
    close = _active_close(plan)
    return (plan['terminal'].get('market_source') != market.PUBLIC_PAPER
            and tape['connected'] and plan['group'] is None and not plan['risk_halt']
            and (close is None or close['state'] == 'DRAFT'))


def _quantity_step(plan):
    if plan['terminal'].get('market_source') != market.PUBLIC_PAPER:
        return STEP
    # Preserve the common lot grid for the slider. Current venue constraints
    # are checked again when pricing and submitting the close.
    return d(plan['terminal'].get('quantity_step', STEP))


def _demo_wait_can_reuse(plan, tape, engine, now):
    """An empty deterministic fixture can reuse an observation for up to four seconds."""
    expiry = plan['expires_at']
    return (plan['terminal'].get('market_source') != market.PUBLIC_PAPER and not plan['orders']
            and plan['status'] == 'WAIT_OPEN' and plan['group'] is None and _active_close(plan) is None
            and not plan['terminal']['open']['funding_min'] and not plan['paused'] and not plan['end_open']
            and not plan['risk_halt'] and tape['connected'] and tape['market'] == 'normal'
            and (expiry is None or now < expiry) and engine._fresh(plan, now)
            and now - plan['sync_at'] < 4 and plan['reason'] == '等待达到本阶段价差、深度、资金和最小订单条件')


def _quote(books, plan, cap, side, quantity, now, *, total_cash=None):
    sides = {leg: info['side'] if side == 'OPEN' else reverse(info['side']) for leg, info in plan['legs'].items()}
    limits = {leg: quantity for leg in LEGS}
    try:
        candidate = market.entry(books, sides, {}, limits, d(cap), d('-9999.9999'), now,
                                 max_cap=None, total_cash=total_cash)
    except ValueError:
        return None
    if candidate is None:
        return None
    prices = {sides[leg]: market.quote(books[leg], sides[leg], candidate.quantity).average_usdt for leg in LEGS}
    buy, sell = prices['BUY'] * candidate.quantity, prices['SELL'] * candidate.quantity
    fees = (buy + sell) * d('.0005')
    top = {side: (books[leg].asks if side == 'BUY' else books[leg].bids)[0][0] * books[leg].fx
           for leg, side in sides.items()}
    return dict(bp=str((sell / buy - 1) * 10000), quantity=str(candidate.quantity),
                top_bp=str((top['SELL'] / top['BUY'] - 1) * 10000),
                depth_impact_usdt=str((buy - sell) - (top['BUY'] - top['SELL']) * candidate.quantity),
                estimated_fees_usdt=str(fees), net_execution_cost_usdt=str(buy - sell + fees))


def _close_minimum(book, side, quantity):
    priced = market.quote(book, side, quantity) if book is not None and quantity > ZERO else None
    limit = priced.limit if priced else None
    below_qty, below_notional = None, None
    notional = None
    if quantity == ZERO:
        status, notional = 'NO_REMAINDER', ZERO
    elif book is None:
        status = 'MARKET_UNAVAILABLE'
    else:
        below_qty, below_notional = market.minimum_check(book, quantity, limit)
        notional = quantity * limit if limit is not None else None
        if below_qty or below_notional:
            status = 'BELOW_MINIMUM'
        else:
            status = 'MEETS_MINIMUM' if priced else 'MARKET_UNAVAILABLE'
    return dict(quantity=str(quantity), notional=None if notional is None else str(notional),
                limit_price=None if limit is None else str(limit), status=status,
                below_min_qty=below_qty, below_min_notional=below_notional)


def _close_status(plan, engine, books, sides, legs, quantity, tranche, now, accounts_fresh):
    if any(info['observed_at'] is None for info in legs.values()):
        return 'MARKET_UNAVAILABLE', '反向盘口缺失或已过期，等待有效报价'
    if not accounts_fresh:
        return 'ACCOUNT_UNAVAILABLE', '等待最新账户与订单对账'
    if plan['risk_halt']:
        return 'OTHER_LIMIT', '实际成交异常，等待人工复核'
    group = plan['group']
    if group and (d(group['unpaired_qty']) or any(_live(plan['orders'][key]) for key in group['orders'])):
        return 'OTHER_LIMIT', '等待原开仓委托完成对账及配平'
    try:
        engine._valid_books(plan, books, now)
        cash, available = engine._capacities(plan, sides)
        available = {leg: min(value, quantity) for leg, value in available.items()}
        spot_leg = _spot_sell_below_minimum(plan, sides, books, available)
        if spot_leg is not None:
            book = books[spot_leg]
            if any(market.minimum_check(book, quantity, book.bids[0][0])):
                return 'BELOW_MINIMUM', f'{spot_leg} 腿待平数量低于当前最小订单要求'
            return 'INVENTORY', f'{spot_leg} 腿当前已核验的自有现货库存不足'
        rules = plan['closing']
        options = dict(max_cap=None, require_sell_bound=True, hedge_floor_bp=rules['floor_bp'])
        if market.entry(books, sides, cash, available, tranche, d(rules['edge_bp']), now, **options):
            return 'READY', None
        if market.entry(books, sides, cash, available, tranche, d('-9999.9999'), now, **options):
            return 'EDGE_WAIT', '反向价差尚未达到本次触发门槛'
    except ValueError as exc:
        return 'OTHER_LIMIT', str(exc)
    requested = [info['requested']['status'] for info in legs.values()]
    if 'BELOW_MINIMUM' in requested:
        return 'BELOW_MINIMUM', '所选数量按当前反向盘口低于交易所最小订单要求'
    if 'MARKET_UNAVAILABLE' in requested:
        return 'MARKET_UNAVAILABLE', '反向盘口深度不足，所选数量的名义额待核对'
    return 'OTHER_LIMIT', '当前拆单上限、账户可用额度或市场执行条件暂不满足'


def _close_constraints(plan, engine, books, quantity, tranche, now, *, connected):
    with localcontext() as context:
        context.prec = market.CALC_PRECISION
        available = _close_available(plan)
        sides = {leg: reverse(info['side']) for leg, info in plan['legs'].items()}
        accounts_fresh = connected and engine._fresh(plan, now)
        legs = {}
        for leg, info in plan['legs'].items():
            book = books.get(leg)
            try:
                if book is not None:
                    book.validate(now)
            except ValueError:
                book = None
            side = sides[leg]
            left = max(ZERO, d(plan['position_base'][leg]) * direction(info['side']) - quantity)
            inventory = None
            if accounts_fresh and info['product'] == 'SPOT' and side == 'SELL':
                inventory = plan['accounts'][leg]['free_base']
            legs[leg] = dict(venue=info['venue'], symbol=info['symbol'], side=side,
                             min_qty=str(book.min_qty) if book else None,
                             min_notional=str(book.min_notional) if book else None,
                             quote_currency=info['symbol'].split('/')[1],
                             observed_at=float(book.observed_at) if book else None, free_base=inventory,
                             requested=_close_minimum(book, side, quantity), remaining=_close_minimum(book, side, left))
        status, reason = _close_status(plan, engine, books, sides, legs, quantity, tranche, now, accounts_fresh)
        if status in ('READY', 'EDGE_WAIT') and quantity > available and spot_custody.observed_outside(plan) > ZERO:
            status, reason = 'INVENTORY', '所内现货不足以完成本次计划，请先转回现货或修改平仓数量'
        return dict(available_quantity=str(available), requested_quantity=str(quantity),
                    remaining_quantity=format(max(ZERO, _closable(plan) - quantity).normalize(), 'f'),
                    status=status, reason=reason, legs=legs)


class Terminal:
    """The Dashboard lifecycle worker; it has only a local simulated dispatch path."""

    def __init__(self, directory, clock=time, *, private_capture=None, public_market=None, spot_fixture=False):
        self.directory = Path(directory)
        if private_capture is not None:
            from .private_venue import PrivateCaptureBackend

            if type(private_capture) is not PrivateCaptureBackend:
                raise PlanError('仅支持无外发的私有请求捕获')
            self.directory /= 'private-capture'
        self._private_capture = private_capture
        self.public_market = public_market
        self.spot_fixture = spot_fixture and private_capture is None and public_market is None
        self.clock = clock
        self._registry = Store(self.directory / 'terminal.sqlite3', application_id=0x544C5433,
                               initial=dict(open_ids=[], open_requests={}, faults={}, funding={}, equity={}, inventory={}))
        self._engines = {}

    def _books(self, plan, now, scenario='normal', *, venue=None, tape=None):
        source = plan.get('terminal', {}).get('market_source')
        if source != market.PUBLIC_PAPER:
            bounds = venue.execution_bounds(plan, tape=tape) if venue else None
            return books_for(plan, now, scenario, execution_bounds=bounds), None
        if self.public_market is None or scenario == 'stale':
            return {}, '公开盘口不可用，等待重新连接'
        self.public_market.request(plan['legs'])
        books, reason = self.public_market.books(plan['legs'], now)
        bounds = GuardedReplayVenue.paper_bounds(plan, books)
        return {leg: replace(book, sell_execution_bound=bounds[leg]) for leg, book in books.items()}, reason

    def _bundle(self, open_id):
        if open_id not in self._engines:
            path = self.directory / open_id
            source = 'OFFLINE_REPLAY' if self._private_capture is None else PRIVATE_CAPTURE_SOURCE
            engine = Engine(path / 'plan.sqlite3', self.clock, reconciliation_source=source)
            self._engines[open_id] = engine, GuardedReplayVenue(path / 'fixture.sqlite3')
        return self._engines[open_id]

    def _find(self, registry, plan_id):
        if plan_id in registry['open_ids']:
            return self._bundle(plan_id)
        for open_id in registry['open_ids']:
            engine, venue = self._bundle(open_id)
            if plan_id in engine.read()['plan']['terminal']['closes']:
                return engine, venue
        raise PlanError('交易计划不存在')

    def preview_open(self, raw):
        now = timestamp(self.clock())
        spec, _ = _open_spec(raw, now)
        source = market.PUBLIC_PAPER if self.public_market else market.OFFLINE_DEMO
        plan = {**spec, 'phase': 'OPEN', 'terminal': {'market_source': source}}
        return self._preview(plan, now, spec.get('tranche_usdt', CAP), 'OPEN', None,
                             total_cash=d(spec['target_usdt']))

    def preview_close(self, open_id, raw):
        exact_fields(raw, ('quantity', 'closing'), ('tranche_usdt',))
        def read(registry):
            if open_id not in registry['open_ids']:
                raise PlanError('原持仓不存在')
            engine, venue = self._bundle(open_id)
            plan = engine.read()['plan']
            if plan['terminal']['active_close_id'] is not None:
                raise PlanError('该持仓已有待确认或正在处理的平仓计划')
            rules = _rules(raw['closing'])
            quantity = d(_close_quantity(raw['quantity'], plan))
            tranche = _positive(raw.get('tranche_usdt', CAP), '每笔子单上限')
            tape = venue.data
            now = timestamp(self.clock())
            close_plan = {**plan, 'phase': 'CLOSE', 'closing': rules, 'tranche_usdt': str(tranche)}
            books, market_reason = self._books(close_plan, now, tape['market'] if tape['connected'] else 'stale',
                                              venue=venue)
            quote = _quote(books, close_plan, tranche, 'CLOSE', quantity, now)
            constraints = _close_constraints(close_plan, engine, books, quantity, tranche, now, connected=tape['connected'])
            return dict(source='SIMULATION', phase='CLOSE', observed_at=now if quote else None,
                        price_source=plan['terminal'].get('market_source', market.OFFLINE_DEMO),
                        reason=None if quote else market_reason or constraints['reason'] or '当前所选数量缺少完整的反向报价',
                        quote=quote, close_constraints=constraints)

        return self._registry.change(read)

    def _preview(self, plan, now, tranche, phase, quantity, *, total_cash=None):
        books, reason = self._books(plan, now)
        result = _quote(books, plan, tranche, phase, quantity, now, total_cash=total_cash)
        return dict(source='SIMULATION', phase=phase, observed_at=now if result else None,
                    price_source=plan['terminal']['market_source'],
                    reason=None if result else reason or '盘口、拆单额度或最小交易量暂不满足，请核对输入与数据状态',
                    quote=result)

    def create_open(self, raw, request_key=None):
        digest = _request(raw, request_key)

        def apply(registry):
            found = _prior(registry['open_requests'], request_key, digest)
            if found is not None:
                return found
            spec, funding = _open_spec(raw, timestamp(self.clock()))
            key = uuid4().hex
            engine, venue = self._bundle(key)
            engine.save_draft(spec, terminal_id=key, funding_min=funding,
                              market_source=market.PUBLIC_PAPER if self.public_market else None)
            venue.bind(engine.read()['plan'])
            registry['open_ids'].append(key)
            if request_key is not None:
                registry['open_requests'][request_key] = dict(digest=digest, id=key)
            return key

        return self._registry.change(apply)

    def create_close(self, open_id, raw, request_key=None):
        digest = _request(raw, request_key)

        def locked(registry):
            if open_id not in registry['open_ids']:
                raise PlanError('原持仓不存在')
            engine, _ = self._bundle(open_id)

            def apply(state):
                plan = state['plan']
                terminal = plan['terminal']
                requests = terminal.setdefault('close_requests', {})
                found = _prior(requests, request_key, digest)
                if found is not None:
                    return found
                exact_fields(raw, ('closing',), ('quantity', 'tranche_usdt'))
                if terminal['active_close_id'] is not None:
                    raise PlanError('该持仓已有待确认或正在处理的平仓计划')
                now = timestamp(self.clock())
                key = uuid4().hex
                close = dict(id=key, state='DRAFT', revision=1, created_at=now, confirmed_at=None, finished_at=None,
                             quantity=_close_quantity(raw.get('quantity'), plan),
                             tranche_usdt=str(_positive(raw.get('tranche_usdt', CAP), '每笔子单上限')),
                             closing=_rules(raw['closing']), closed_quantity={leg: '0' for leg in LEGS},
                             paused=False, stop=None, reason=None)
                terminal['closes'][key] = close
                terminal['active_close_id'] = key
                if request_key is not None:
                    requests[request_key] = dict(digest=digest, id=key)
                _record(state, now, 'DRAFT', '新建独立平仓草案', plan=key, position=open_id)
                return key

            return engine._change(apply)

        return self._registry.change(locked)

    def record_spot_custody(self, open_id, raw, *, request_key=None):
        digest = _request(raw, request_key)
        action = raw.get('action') if isinstance(raw, dict) else None
        movement = action in ('SIM_OUT', 'SIM_IN')
        if self._private_capture is not None or (movement and not self.spot_fixture):
            raise PlanError('当前模式不支持此现货库存操作')

        def locked(registry):
            if open_id not in registry['open_ids']:
                raise PlanError('原持仓不存在')
            engine, venue = self._bundle(open_id)

            def apply(state):
                plan = state['plan']
                terminal = plan['terminal']
                requests = terminal.setdefault('spot_custody_requests', {})
                found = _prior(requests, request_key, digest)
                if found is not None:
                    return found
                leg = spot_custody.spot_leg(plan)
                if leg is None or (action != 'RETURN' and d(plan['position_base'][leg]) <= ZERO):
                    raise PlanError('该持仓没有可登记的现货买入腿')
                if movement and not _spot_movement_allowed(plan, venue.data):
                    raise PlanError('请在委托完成核对且无执行中的平仓计划时模拟现货转移')
                revision, kind, message, details = spot_custody.apply(plan, leg, raw)
                now = timestamp(self.clock())
                _record(state, now, kind, message, plan=open_id, **details)
                if movement:
                    engine._invalidate(plan, now)
                if request_key is not None:
                    requests[request_key] = dict(digest=digest, id=revision)
                return revision

            return engine._change(apply)

        return self._registry.change(locked)

    def action(self, plan_id, action, raw):
        if action not in ACTION_LABELS:
            raise PlanError('未知的计划操作')
        if action in GROUP_ACTIONS:
            exact_fields(raw, ('revision', 'group'))
            if self._private_capture is not None or type(raw['group']) is not str or not GROUP_ID.fullmatch(raw['group']):
                raise PlanError('当前执行路径或订单组不支持此操作')
        else:
            exact_fields(raw, (), ('revision', *OPEN_TERMS, *CLOSE_TERMS) if action == 'modify' else ('revision',))
        revision = raw.get('revision')
        if 'revision' in raw and (type(revision) is not int or revision < 1):
            raise PlanError('计划版本无效')

        def locked(registry):
            engine, _ = self._find(registry, plan_id)

            def apply(state):
                plan = state['plan']
                terminal = plan['terminal']
                close = None if plan_id == plan['id'] else terminal['closes'][plan_id]
                intent = terminal['open'] if close is None else close
                if revision is not None and revision != intent['revision']:
                    raise PlanError('计划已更新，请刷新后重新确认')
                if action not in _available(plan, close, group_controls=self._private_capture is None):
                    raise PlanError('当前计划状态无法执行此操作')
                now = timestamp(self.clock())
                previous = None
                group = None
                event_type, message = action.upper(), ACTION_LABELS[action]
                if action in GROUP_ACTIONS:
                    group = _group_for(plan, close)
                    if group is None or group['id'] != raw['group']:
                        raise PlanError('当前订单组已更新，请重新核对')
                    if action == 'take-over':
                        group['operator_owner'] = 'USER'
                        if group.pop('operator_return_at', None) is not None:
                            event_type, message = 'RETURN_CANCELED', '已取消交回，本组继续由人工接管'
                    elif action == 'check-original':
                        group['operator_check_at'] = now
                    else:
                        group['operator_return_at'] = now
                elif action == 'modify':
                    previous = self._modify(plan, close, {k: v for k, v in raw.items() if k != 'revision'}, now)
                elif action == 'confirm':
                    self._confirm(state, engine, plan, close, now)
                elif action == 'cancel':
                    if close is None:
                        _stop_open(state, plan, now, 'CANCELED', '用户取消开仓剩余意图')
                    else:
                        close.update(stop='CANCELED', reason='用户取消平仓剩余意图')
                        if close['state'] == 'DRAFT':
                            close.update(state='CANCELED', finished_at=now)
                            terminal['active_close_id'] = None
                else:
                    control = plan if close is None else close
                    control['paused'] = action == 'pause'
                    if action == 'resume':
                        control.pop('dispatch_denial_reason', None)
                        group = _group_for(plan, close)
                        if group:
                            group.pop('dispatch_denied_order', None)
                if plan['confirmed_at'] is not None and action not in ('check-original', 'take-over'):
                    engine._invalidate(plan, now)
                intent['revision'] += 1
                _record(state, now, event_type, message, plan=plan_id, position=plan['id'],
                        **({} if group is None else {'group': group['id']}),
                        **({} if previous is None else {'previous_terms': previous}))
                return intent['revision']

            return engine._change(apply)

        return self._registry.change(locked)

    @staticmethod
    def _confirm(state, engine, plan, close, now):
        if close is None:
            if plan['expires_at'] is not None and now >= plan['expires_at']:
                raise PlanError('开仓计划已过期')
            plan.update(confirmed_at=now, status='WAIT_OPEN', reason='等待首次双腿账户与订单对账')
            return
        _close_quantity(close['quantity'], plan)
        close.update(state='ACTIVE', confirmed_at=now)
        if not plan['end_open']:
            _stop_open(state, plan, now, 'CANCELED', '已确认平仓，停止原计划的剩余开仓意图')
        engine._invalidate(plan, now)

    @staticmethod
    def _modify(plan, close, terms, now):
        keys = OPEN_TERMS if close is None else CLOSE_TERMS
        if not terms or not set(terms) <= set(keys):
            raise PlanError('请选择本阶段可修改的计划参数')
        intent = plan['terminal']['open'] if close is None else close
        current = {key: (intent if key == 'funding_min' or close is not None else plan)[key] for key in keys}
        if 'tranche_usdt' in terms:
            terms['tranche_usdt'] = str(_positive(terms['tranche_usdt'], '每笔子单上限'))
        if close is None:
            if 'target_usdt' in terms:
                target = _positive(terms['target_usdt'], '计划总金额')
                if target < sum(d(value) for value in plan['terminal']['used_open_usdt'].values()):
                    raise PlanError('新目标不能低于两腿已成交的名义金额')
                terms['target_usdt'] = str(target)
            if terms.get('expires_at') is not None and timestamp(terms['expires_at']) <= now:
                raise PlanError('开仓有效期必须晚于当前时间')
            if 'opening' in terms:
                terms['opening'] = _rules(terms['opening'])
            if 'funding_min' in terms:
                intent['funding_min'] = _funding_min(terms.pop('funding_min'), plan['legs'])
            plan.update(terms)
        else:
            if 'quantity' in terms:
                terms['quantity'] = _close_quantity(terms['quantity'], plan, close)
            if 'closing' in terms:
                terms['closing'] = _rules(terms['closing'])
            close.update(terms)
            if plan['phase'] == 'CLOSE':
                plan['closing'] = close['closing']
        return current

    def _funding(self, registry, plan, now):
        if plan['terminal'].get('market_source') == market.PUBLIC_PAPER:
            return self.public_market.funding(plan['legs'], now) if self.public_market else {}
        result = {}
        for leg, info in plan['legs'].items():
            if info['product'] == 'SPOT':
                result[leg] = None
                continue
            interval, rate = FUNDING[info['venue']]
            seconds = interval * 3600
            entry = dict(rate=rate, interval_hours=interval, next_at=(int(now) // seconds + 1) * seconds,
                         observed_at=now, stale=False)
            override = registry['funding'].get(plan['id'], {}).get(leg)
            if override:
                entry.update(override)
            entry['stale'] = entry['stale'] or not 0 <= now - entry['observed_at'] <= 120 or entry['next_at'] <= now
            result[leg] = entry
        return result

    def get(self, plan_id):
        def read(registry):
            engine, venue = self._find(registry, plan_id)
            state = engine.read()
            plan = state['plan']
            close = None if plan_id == plan['id'] else plan['terminal']['closes'][plan_id]
            now = timestamp(self.clock())
            plan_detail = _project(plan, engine, now, close, detail=True)
            tape = venue.data
            scenario = tape['market'] if tape['connected'] else 'stale'
            books, market_reason = self._books(plan, now, scenario, venue=venue)
            draft_close = close is not None and plan_detail['status'] == 'DRAFT'
            waiting_close = (close is not None and plan_detail['status'] == 'WAITING' and
                             plan['phase'] == 'CLOSE' and plan['group'] is None)
            close_plan, close_books = plan, books
            if draft_close:
                close_plan = {**plan, 'phase': 'CLOSE', 'closing': close['closing']}
                close_books, market_reason = self._books(close_plan, now, scenario, venue=venue)
            used = sum(d(value) for value in plan['terminal']['used_open_usdt'].values())
            total = max(ZERO, d(plan['target_usdt']) - used)
            opened = _quote(books, plan, plan['tranche_usdt'], 'OPEN', None, now, total_cash=total)
            close_available = _close_available(plan)
            quantity = close_available
            if close:
                remaining = max(ZERO, d(close['quantity']) - max(d(q) for q in close['closed_quantity'].values()))
                quantity = min(quantity, remaining)
            closed = _quote(close_books, close_plan, close['tranche_usdt'] if close else plan['tranche_usdt'],
                            'CLOSE', quantity, now)
            viewed = closed if close else opened
            quote = dict(source='SIMULATION', currency='USDT', observed_at=now if opened or closed else None,
                         price_source=plan['terminal'].get('market_source', market.OFFLINE_DEMO),
                         book_at=min(float(book.observed_at) for book in books.values()) if books else None,
                         reason=market_reason,
                         open_bp=opened['bp'] if opened else None, close_bp=closed['bp'] if closed else None,
                         quantity=viewed['quantity'] if viewed else None,
                         close_quantity=closed['quantity'] if closed else None,
                         close_estimated_fees_usdt=closed['estimated_fees_usdt'] if closed else None,
                         close_net_execution_cost_usdt=closed['net_execution_cost_usdt'] if closed else None,
                         close_top_bp=closed['top_bp'] if closed else None,
                         close_depth_impact_usdt=closed['depth_impact_usdt'] if closed else None,
                         estimated_fees_usdt=viewed['estimated_fees_usdt'] if viewed else None,
                         net_execution_cost_usdt=viewed['net_execution_cost_usdt'] if viewed else None,
                         top_bp=viewed['top_bp'] if viewed else None,
                         depth_impact_usdt=viewed['depth_impact_usdt'] if viewed else None,
                         funding=self._funding(registry, plan, now))
            events = [event for event in reversed(state['events']) if close is None or event.get('plan') == plan_id or
                      event.get('order') in plan['orders'] and plan['orders'][event['order']].get('terminal_plan_id') == plan_id]
            accounting = summarize({**plan, 'needs_sync': not engine._fresh(plan, now)}, books, now,
                                   exit_fee_bps={'A': '5', 'B': '5'},
                                   close_limit=close_available if spot_custody.observed_outside(plan) else None)
            accounting['funding_bills'] = [row for row in plan['cashflows']
                                           if row['kind'] == 'FUNDING']
            accounting['funding_ledger'] = plan.get('funding_ledger', {})
            progress = _position_progress(plan)
            position = _position(plan, progress, detail=close is None)
            result = dict(plan=plan_detail, position=position,
                          position_progress=progress, market=quote, accounting=accounting, events=events[:100])
            if close is None and position is None and plan['status'] == 'COMPLETE' and plan['terminal']['closes']:
                latest = max((row for row in plan['terminal']['closes'].values() if row['state'] == 'HEDGED'),
                             key=lambda row: row['finished_at'], default=None)
                if latest is not None:
                    result['historical_completion'] = _historical_completion(plan, latest)
            if close is None:
                custody = position.get('spot_custody') if position is not None else None
                if position is None and plan['terminal'].get('spot_custody'):
                    leg = spot_custody.spot_leg(plan)
                    if leg is not None:
                        custody = spot_custody.balances(plan, leg, detail=True)
                        custody['archived'] = True
                        result['spot_custody'] = custody
                if custody is not None:
                    custody['events'] = [row for row in events if row['type'] in (
                        'SPOT_LOCATION_REGISTERED', 'SPOT_LOCATION_RETURNED')]
                    custody['movement_allowed'] = (
                        position is not None and self.spot_fixture and _spot_movement_allowed(plan, tape))
            if (draft_close or waiting_close) and remaining > ZERO:
                constraints = _close_constraints(
                    close_plan, engine, close_books, remaining, d(close['tranche_usdt']), now,
                    connected=tape['connected'])
                result['close_constraints'] = constraints
                if waiting_close and constraints['reason'] is not None:
                    plan_detail['reason'] = constraints['reason']
            return result

        return self._registry.change(read)

    def _records(self, registry):
        return [(engine, venue, engine.read()['plan'], venue.data)
                for engine, venue in (self._bundle(key) for key in registry['open_ids'])]

    @staticmethod
    def _account_views(records, registry, now):
        views = {}
        for venue, name in VENUE_NAMES.items():
            key = 'sim-' + venue
            equity = d(registry['equity'].get(key, FIXTURE_EQUITY))
            views[key] = dict(id=key, venue=venue, name=name + ' 模拟账户', mode='CROSS', source='SIMULATION',
                              observed_at=now, status='NORMAL', equity_usdt=equity,
                              frozen_usdt=ZERO, gross_usdt=ZERO, positions=[], orders=[],
                              spot_inventory=registry.get('inventory', {}).get(key, {}), risk_restricted=False, frozen_unknown=False)
        for _engine, _venue, plan, tape in records:
            positions = {leg: ZERO for leg in LEGS}
            last_prices = {}
            for fill in tape['fills']:
                order = tape['orders'][fill['order_id']]
                positions[order['leg']] += d(fill['qty']) * direction(order['side'])
                if fill.get('price_source') == market.PUBLIC_PAPER:
                    last_prices[order['leg']] = d(fill['price']) * d(order['fx'])
            spot_leg = spot_custody.spot_leg(plan)
            outside = spot_custody.observed_outside(plan)
            if spot_leg is not None and outside:
                positions[spot_leg] -= outside
            for leg, info in plan['legs'].items():
                view = views[info['account']]
                if (not tape['connected'] and plan['confirmed_at'] is not None and plan['status'] != 'COMPLETE' or
                        tape['plan'] != plan['id'] and plan['orders']):
                    view['status'] = 'UNKNOWN'
                view['risk_restricted'] |= bool(plan['risk_halt'])
                position = positions[leg]
                if position:
                    price = last_prices.get(leg, d(50000 if leg == 'A' else 50800))
                    view['gross_usdt'] += abs(position) * price
                    view['positions'].append(dict(plan_id=plan['id'], symbol=info['symbol'], product=info['product'],
                                                  side='BUY' if position > ZERO else 'SELL', quantity=str(position)))
                for order in tape['orders'].values():
                    if order['leg'] == leg and order['venue_state'] == 'WORKING':
                        view['orders'].append(dict(id=order['id'], plan_id=order['terminal_plan_id'], phase=order['phase'],
                                                   symbol=info['symbol'], product=info['product'], side=order['side'],
                                                   reduce_only=order['reduce_only'],
                                                   quantity=order['quantity'], limit_price=order['limit_price'],
                                                   filled_qty=order['cumulative']))
                        bound = order.get('bound_price_usdt')
                        if bound is None or order['side'] == 'SELL' and not order.get('sell_execution_bound'):
                            view.update(risk_restricted=True, frozen_unknown=True)
                        else:
                            view['frozen_usdt'] += (d(order['quantity']) - d(order['cumulative'])) * d(bound)
        for view in views.values():
            if view['status'] == 'UNKNOWN':
                view.update(equity_usdt=None, frozen_usdt=None, gross_usdt=None, available_margin_usdt=None,
                            margin_risk_rate=None, positions=None, orders=None, observed_at=None, spot_inventory=None)
                continue
            equity, gross, frozen = (view[key] for key in ('equity_usdt', 'gross_usdt', 'frozen_usdt'))
            used = gross + frozen
            view.update(available_margin_usdt=str(max(ZERO, equity - used)),
                        margin_risk_rate=None if not equity else str(used / equity),
                        equity_usdt=str(equity), gross_usdt=str(gross), frozen_usdt=str(frozen))
            if view['frozen_unknown']:
                view.update(frozen_usdt=None, available_margin_usdt=None, margin_risk_rate=None)
            if view['risk_restricted'] or not equity or used >= equity:
                view['status'] = 'HIGH_RISK'
            elif used >= equity * d('.8'):
                view['status'] = 'ATTENTION'
        return views

    def state(self):
        def read(registry):
            records = self._records(registry)
            now = timestamp(self.clock())
            plans, positions, risks = [], [], []
            accounts = self._account_views(records, registry, now)
            for engine, _venue, plan, tape in records:
                plans.append(_project(plan, engine, now))
                plans.extend(_project(plan, engine, now, close) for close in plan['terminal']['closes'].values())
                position = _position(plan)
                if position is not None:
                    positions.append(position)
                group = plan['group']
                if group is None:
                    if plan['risk_halt']:
                        risks.append(dict(plan_id=plan['id'], kind='PROTECTION', observed_at=now,
                                          protection='FAILED', unpaired_usdt=None))
                    continue
                active = [plan['orders'][key] for key in group['orders'] if _live(plan['orders'][key])]
                close = _active_close(plan) if group['phase'] == 'CLOSE' else None
                identity = close['id'] if close else plan['id']
                uncertain = (not tape['connected'] or plan['sync_instance'] != engine.instance or
                             (plan['reason'] or '').startswith(('对账未通过', '模拟执行或对账失败')) or
                             (plan['sync_at'] is not None and now - plan['sync_at'] > 5) or
                             any(accounts[leg['account']]['status'] == 'UNKNOWN' for leg in plan['legs'].values()))
                if active and uncertain:
                    risks.append(dict(plan_id=identity, kind='ORDER_UNKNOWN', observed_at=now, protection='UNKNOWN'))
                protection_failed = plan['risk_halt'] or (
                    group.get('dispatch_denied_order') and d(group['unpaired_qty']) > ZERO)
                if group.get('alerted') or group.get('first_frozen') or protection_failed:
                    risks.append(dict(plan_id=identity, kind='PROTECTION', observed_at=now,
                                      protection='FAILED' if protection_failed else 'UNKNOWN' if uncertain else 'ACTIVE',
                                      unpaired_usdt=None if uncertain else group['unpaired_value']))
            return dict(mode='SIMULATION', live_enabled=False, execution_adapter='NAUTILUS_CONTROLLED',
                        plans=sorted(plans, key=lambda p: p['created_at'], reverse=True),
                        positions=positions, accounts=list(accounts.values()), risks=risks)

        return self._registry.change(read)

    @staticmethod
    def _spot_free_base(row, info):
        asset = info['symbol'].split('/')[0]
        # Coins bought for a different open hedge remain assigned to that hedge.
        unallocated_only = info['side'] == 'SELL'
        inventory = d(row['spot_inventory'].get(asset, '0'))
        inventory += sum((d(position['quantity']) for position in row['positions']
                          if position['product'] == 'SPOT' and position['symbol'].split('/')[0] == asset and
                          (not unallocated_only or d(position['quantity']) < ZERO)), ZERO)
        sell_orders = [order for order in row['orders'] if order['product'] == 'SPOT' and order['side'] == 'SELL'
                       and order['symbol'].split('/')[0] == asset and (not unallocated_only or order['phase'] == 'OPEN')]
        reserved = sum((d(order['quantity']) - d(order['filled_qty']) for order in sell_orders), ZERO)
        return max(ZERO, inventory - reserved)

    @staticmethod
    def _accounts_for(plan, views):
        accounts = {}
        for leg, info in plan['legs'].items():
            row = views[info['account']]
            if row['status'] == 'UNKNOWN':
                return None
            positions = [d(item['quantity']) for item in row['positions']
                         if item['symbol'] == info['symbol'] and item['product'] == info['product']]
            native = sum(positions, ZERO)
            available = ZERO if row['available_margin_usdt'] is None else d(row['available_margin_usdt'])
            if plan['phase'] == 'OPEN' and info['product'] == 'PERP':
                opposite_order = any(order['phase'] == 'OPEN' and order['product'] == 'PERP' and
                                     order['symbol'] == info['symbol'] and order['side'] != info['side']
                                     for order in row['orders'])
                if native * direction(info['side']) < ZERO or opposite_order:
                    available = ZERO
            free_base = Terminal._spot_free_base(row, info) if info['product'] == 'SPOT' else ZERO
            if info['product'] == 'SPOT' and info['side'] == 'BUY':
                assigned = sum((d(item['quantity']) for item in row['positions'] if item['plan_id'] == plan['id']
                                and item['symbol'] == info['symbol'] and item['product'] == 'SPOT'), ZERO)
                free_base = min(free_base, _available_spot(plan, leg, assigned))
            if row['risk_restricted'] and plan['phase'] == 'OPEN' and plan['group'] is None:
                available, free_base = ZERO, ZERO
            close_id = plan['terminal']['active_close_id']
            pending_reduce = sum((
                d(order['quantity']) - d(order['filled_qty']) for order in row['orders']
                if order['reduce_only'] and order['plan_id'] != close_id and order['symbol'] == info['symbol']
                and order['product'] == info['product'] and order['side'] == reverse(info['side'])
            ), ZERO)
            accounts[leg] = Account(available, free_base, d(row['equity_usdt']),
                                    d(row['gross_usdt']), ZERO, native, pending_reduce)
        return accounts

    def tick(self):
        """Advance confirmed intents only, under a cross-process account observation fence."""
        if self._private_capture is not None:
            # Commit account/symbol ownership before any plan ledger can accept a bill.
            self._registry.change(self._private_capture.register_funding_owners)

        def work(registry):
            records = self._records(registry)
            views = None
            empty_demo_accounts = (not registry['equity'] and not registry['inventory']
                                   and not any(plan['orders'] or tape['orders'] for _, _, plan, tape in records))
            for index, (engine, venue, plan, tape) in enumerate(records):
                now = timestamp(self.clock())
                if ((plan['status'] == 'COMPLETE' and self._private_capture is None)
                        or (plan['status'] == 'DRAFT' and plan['end_open'])):
                    continue
                funding = self._funding(registry, plan, now)
                if plan['status'] == 'DRAFT':
                    if plan['expires_at'] is not None and now >= plan['expires_at']:
                        engine.step({}, funding=funding)
                    continue
                if self._private_capture is not None:
                    self._private_capture.advance(registry, engine, plan, funding, now)
                    continue
                if empty_demo_accounts and _demo_wait_can_reuse(plan, tape, engine, now):
                    continue
                try:
                    if (tape['plan'] != plan['id'] or tape.get('legs') != plan['legs']
                            or tape.get('terminal') != bool(plan.get('terminal'))):
                        venue.bind(plan)
                        tape = venue.data
                        records[index] = engine, venue, plan, tape
                        views = None
                    if views is None:
                        views = self._account_views(records, registry, now)
                    accounts = self._accounts_for(plan, views)
                    if accounts is None or not tape['connected']:
                        if not plan['needs_sync']:
                            engine.disconnect('模拟账户或委托结果未知，等待权威对账')
                        engine.step({}, funding=funding)
                    else:
                        previous = max(value for value in (0, plan['sync_at'], plan['sync_floor']) if value is not None)
                        if now > previous:
                            books, _ = self._books(plan, now, tape['market'], venue=venue, tape=tape)
                            frame = venue.snapshot(plan, now, accounts=accounts, books=books, tape=tape)
                            if plan['group'] is None and _active_close(plan) is None:
                                self._advance(registry, engine, venue, plan, tape['market'], funding, frame.accounts,
                                              now, reconciliation=(frame, books))
                            elif engine.reconcile(frame):
                                current = engine.read()['plan']
                                self._advance(registry, engine, venue, current, tape['market'], funding, frame.accounts, now)
                except PlanError:
                    engine.disconnect('模拟执行或对账失败，等待确认原委托')
                current, updated_tape = engine.read()['plan'], venue.data
                empty_demo_accounts = empty_demo_accounts and not (current['orders'] or updated_tape['orders'])
                records[index] = engine, venue, current, updated_tape
                if any(updated_tape[key] != tape[key] for key in ('connected', 'orders', 'fills')) or (
                        current['risk_halt'] != plan['risk_halt']):
                    views = None

        return self._registry.change(work)

    def _advance(self, registry, engine, venue, plan, scenario, funding, accounts, now, *, reconciliation=None):
        public = plan['terminal'].get('market_source') == market.PUBLIC_PAPER
        if reconciliation is not None:
            frame, books = reconciliation
            result = engine.reconcile_and_step(frame, books, funding=funding)
            if result is False:
                return
            command, persisted = result
            if command is None:
                return
        else:
            close = _active_close(plan)
            group = plan['group']
            settling = group and d(group['unpaired_qty']) == ZERO and all(
                not _live(plan['orders'][key]) for key in group['orders'])
            transitioning = (group is None or settling) and close and close['state'] == 'ACTIVE' and plan['end_open']
            book_plan = plan
            if settling or transitioning:
                book_plan = {**plan, 'phase': 'CLOSE' if transitioning else plan['phase'], 'group': None}
            books, _ = self._books(book_plan, now, scenario, venue=venue)
            command = engine.step(books, funding=funding)
            persisted = engine.read()['plan']
        fault = registry['faults'].get(plan['id'])
        if command is not None and command['action'] == 'CANCEL':
            key = command['id']
            if fault == 'late_cancel':
                order = venue.data['orders'][key]
                remaining = d(order['quantity']) - d(order['cumulative'])
                if remaining:
                    venue.settle_fill(key, remaining, terminal=True, now=now)
                registry['faults'].pop(plan['id'], None)
            venue.cancel(command, plan=persisted, book=books.get(command['leg']), now=now)
            return
        if command is not None:
            leg = command['leg']
            try:
                if public:
                    bounds = {key: book.sell_execution_bound for key, book in books.items()}
                    venue.accept(command, plan=persisted, book=books[leg], account=accounts[leg], now=now,
                                 paper_bounds=bounds)
                else:
                    venue.accept(command, plan=persisted, book=books[leg], account=accounts[leg], now=now)
            except DispatchDenied as error:
                engine.pause_on_dispatch_denial(command['id'], str(error))
                return
            if fault == 'unknown_submit':
                venue.set_conditions(connected=False)
                engine.disconnect('模拟交易所已接受，提交回执未知')
                registry['faults'].pop(plan['id'], None)
                return
            if command['policy'] == 'IOC':
                order = venue.data['orders'][command['id']]
            else:
                return
        else:
            current = persisted
            close = _active_close(current) if current['phase'] == 'CLOSE' else None
            halted = (close['paused'] or close['stop']) if close else (
                current['paused'] or current['end_open'] or _funding_gate(current, funding, now)[0] is not None)
            if scenario != 'normal' or halted or not engine._fresh(current, now):
                return
            order = next((item for item in venue.data['orders'].values() if item['venue_state'] == 'WORKING'), None)
            if order is None:
                return
        remaining = d(order['quantity']) - d(order['cumulative'])
        if public:
            self._match_public(venue, order, books.get(order['leg']), now)
            return
        if fault in ('first_partial', 'hedge_partial') and order['role'] == fault.split('_')[0].upper():
            remaining = (remaining / 2 // STEP) * STEP
            registry['faults'].pop(plan['id'], None)
        if remaining:
            venue.settle_fill(order['id'], remaining, terminal=order['policy'] == 'IOC', now=now)
        elif order['policy'] == 'IOC':
            venue.finish(order['id'])

    @staticmethod
    def _match_public(venue, order, book, now):
        """Consume the displayed levels within the persisted limit and reservation."""
        if (book is not None and order.get('native_spec') == book.native_depth.order_spec()
                and float(book.observed_at) > order.get('last_book_at', -1)):
            remaining = d(order['quantity']) - d(order['cumulative'])
            limit = d(order['limit_price'])
            ceiling = order.get('sell_execution_bound')
            side = order['side']
            for price, size in book.asks if side == 'BUY' else book.bids:
                if not (price <= limit if side == 'BUY' else limit <= price <= d(ceiling['price'])):
                    break
                qty = min(remaining, size)
                if qty <= ZERO:
                    break
                venue.settle_fill(order['id'], qty, price=price, now=now, book_at=book.observed_at)
                remaining -= qty
        if order['policy'] == 'IOC' and venue.data['orders'][order['id']]['venue_state'] == 'WORKING':
            venue.finish(order['id'])

    def scenario(self, plan_id, name):
        """Fault injection for local verification, used only by the fixture harness."""
        def work(registry):
            engine, venue = self._find(registry, plan_id)
            plan = engine.read()['plan']
            venue.bind(plan)
            if name == 'disconnect':
                venue.set_conditions(connected=False)
                engine.disconnect()
            elif name == 'restore':
                venue.set_conditions(connected=True, market='normal', sell_bound_available=True)
            elif name == 'unbounded':
                venue.set_conditions(market='normal', sell_bound_available=False)
            elif name in ('normal', 'adverse', 'thin', 'stale'):
                venue.set_conditions(market=name, sell_bound_available=True if name == 'normal' else None)
            elif name in ('first_partial', 'hedge_partial', 'late_cancel', 'unknown_submit'):
                registry['faults'][plan['id']] = name
            else:
                raise PlanError('未知的模拟情景')
        return self._registry.change(work)

    def set_funding(self, open_id, leg, rate, *, observed_at, next_at):
        def work(registry):
            if open_id not in registry['open_ids'] or leg not in LEGS:
                raise PlanError('模拟资金费对应的计划或腿不存在')
            plan = self._bundle(open_id)[0].read()['plan']
            if plan['legs'][leg]['product'] != 'PERP':
                raise PlanError('模拟资金费只适用于永续腿')
            registry['funding'].setdefault(open_id, {})[leg] = dict(
                rate=None if rate is None else str(amount(rate, low=d('-1'), high=d('1'))),
                observed_at=timestamp(observed_at), next_at=timestamp(next_at))
        return self._registry.change(work)

    def set_fixture_equity(self, account_id, equity):
        def work(registry):
            if account_id not in {'sim-' + venue for venue in VENUES}:
                raise PlanError('模拟账户不存在')
            registry['equity'][account_id] = str(amount(equity))
        return self._registry.change(work)

    def set_fixture_inventory(self, account_id, asset, quantity):
        def work(registry):
            if account_id not in {'sim-' + venue for venue in VENUES}:
                raise PlanError('模拟账户不存在')
            if type(asset) is not str or not re.fullmatch(r'[A-Z0-9]{2,16}', asset):
                raise PlanError('模拟现货资产标识无效')
            registry.setdefault('inventory', {}).setdefault(account_id, {})[asset] = str(amount(quantity))
        return self._registry.change(work)

    def record_cashflow(self, open_id, event, coverage=None):
        def work(registry):
            if open_id not in registry['open_ids']:
                raise PlanError('原持仓不存在')
            engine, _ = self._bundle(open_id)
            return engine.cashflow(event=event, coverage=coverage)
        return self._registry.change(work)
