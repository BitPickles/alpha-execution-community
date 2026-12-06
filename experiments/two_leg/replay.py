"""Explicit scripted venue facts for lab faults and Dashboard demonstrations."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import re
from threading import RLock
from time import time
from uuid import uuid4

from .engine import Engine
from .market import Book, PUBLIC_PAPER, SellExecutionBound, decimal as d, quote
from .model import LEGS, Account, OrderReport, PlanError, Snapshot, direction, reverse
from .store import Store

ZERO = Decimal(0)
REPLAY_SELL_CEILING = Decimal('51000')
_REPLAY_BOUND_SOURCES = frozenset({'OFFLINE_REPLAY', 'OFFLINE_CONTROLLED'})


def _sell_proof(info, source):
    return SellExecutionBound(REPLAY_SELL_CEILING, source, info['venue'], info['account'], info['product'], info['symbol'])


class ReplayVenue:
    """Independent fixture tape. It emits scripted facts, with no matching algorithm."""

    def __init__(self, path=None):
        self._memory = dict(kind='TWO_LEG_LOCAL_FIXTURE', plan=None, connected=True, market='normal',
                            orders={}, fills=[], absent=[])
        self._lock = RLock()
        self._store = Store(path, application_id=0x544C5654, initial=self._memory) if path is not None else None

    def _change(self, apply):
        if self._store is not None:
            return self._store.change(apply)
        with self._lock:
            return apply(self._memory)

    @property
    def data(self):
        return self._store.read() if self._store is not None else self._change(deepcopy)

    def bind(self, plan):
        def apply(tape):
            if tape['plan'] != plan['id']:
                if plan['orders']:
                    raise PlanError('模拟交易所记录缺失，不能从计划账本反推成交')
                tape.update(plan=plan['id'], connected=True, market='normal', orders={}, fills=[], absent=[],
                            legs=deepcopy(plan['legs']), terminal=bool(plan.get('terminal')),
                            sell_bound_available=True)
            else:
                tape.setdefault('legs', deepcopy(plan['legs']))
                tape.setdefault('terminal', bool(plan.get('terminal')))
                if tape['legs'] != plan['legs'] or tape['terminal'] != bool(plan.get('terminal')):
                    raise PlanError('模拟交易所账户、市场或执行范围已经改变')
        self._change(apply)

    def set_conditions(self, *, connected=None, market=None, sell_bound_available=None):
        if sell_bound_available is not None and type(sell_bound_available) is not bool:
            raise PlanError('模拟上界状态无效')

        def apply(tape):
            if connected is not None:
                tape['connected'] = connected
            if market is not None:
                tape['market'] = market
            if sell_bound_available is not None:
                tape['sell_bound_available'] = sell_bound_available
        self._change(apply)

    def execution_bounds(self, plan, *, source='OFFLINE_REPLAY', tape=None):
        if source not in _REPLAY_BOUND_SOURCES:
            raise PlanError('模拟适配器不能提供该上界来源')
        if not (self.data if tape is None else tape).get('sell_bound_available', True):
            return {}
        return {leg: _sell_proof(info, source) for leg, info in plan['legs'].items()}

    @staticmethod
    def _verify_bound(tape, intent, *, paper_bounds=None, paper_fx=None):
        def scoped(proof, leg):
            source = proof.get('source') if isinstance(proof, dict) else None
            if paper_bounds is not None:
                if leg not in paper_bounds or proof != paper_bounds[leg].record():
                    raise PlanError('模拟卖出上界与当前盘口授权不一致')
                return d(proof['price'])
            if type(source) is not str or source not in _REPLAY_BOUND_SOURCES:
                raise PlanError('模拟委托缺少本适配器的执行上界')
            expected = _sell_proof(tape['legs'][leg], source).record()
            if not tape.get('sell_bound_available', True) or proof != expected:
                raise PlanError('模拟卖出执行上界与适配器不一致')
            return d(expected['price'])

        if (not isinstance(intent.get('terminal_plan_id'), str) or not intent['terminal_plan_id'] or
                intent['phase'] not in ('OPEN', 'CLOSE') or intent['role'] not in ('FIRST', 'HEDGE')):
            raise PlanError('模拟委托缺少持久计划范围')
        fx, limit = d(intent['fx']), d(intent['limit_price'])
        if fx != (1 if paper_fx is None else paper_fx) or limit <= ZERO:
            raise PlanError('模拟执行需要核验后的换算和有效限价')
        sides = {leg: info['side'] if intent['phase'] == 'OPEN' else reverse(info['side'])
                 for leg, info in tape['legs'].items()}
        if intent['side'] != sides[intent['leg']]:
            raise PlanError('模拟委托与计划方向不一致')
        if intent['role'] == 'FIRST':
            sell_leg = next(leg for leg, side in sides.items() if side == 'SELL')
            scoped(intent.get('pair_sell_execution_bound'), sell_leg)
        expected = limit
        if intent['side'] == 'SELL':
            expected = scoped(intent.get('sell_execution_bound'), intent['leg'])
            if limit > expected:
                raise PlanError('模拟卖单限价超出执行上界')
        if d(intent.get('bound_price_usdt')) != expected * fx:
            raise PlanError('模拟委托的预留上界与最终请求不一致')

    def accept(self, intent, *, venue_order_id=None, paper_spec=None, paper_bounds=None, paper_fx=None):
        def apply(tape):
            key = intent['id']
            if not tape['connected'] or not tape['plan'] or intent.get('plan_id') != tape['plan']:
                raise PlanError('模拟交易所当前不能受理该计划的委托')
            if key in tape['orders'] or key in tape['absent']:
                raise PlanError('模拟交易所拒绝重复或已经核销的迟到委托')
            if tape.get('terminal'):
                self._verify_bound(tape, intent, paper_bounds=paper_bounds, paper_fx=paper_fx)
            elif 'terminal_plan_id' in intent:
                raise PlanError('通用终端委托不能使用旧实验撮合范围')
            if venue_order_id is not None and (type(venue_order_id) is not str or
                    not re.fullmatch(r'[1-9][0-9]{0,19}', venue_order_id)):
                raise PlanError('模拟交易所订单编号无效')
            native_id = venue_order_id if venue_order_id is not None else 'sim-' + key
            if any(order['venue_order_id'] == native_id for order in tape['orders'].values()):
                raise PlanError('模拟交易所订单编号重复')
            tape['orders'][key] = dict(intent, venue_order_id=native_id, cumulative='0', venue_state='WORKING')
            if paper_spec is not None:
                tape['orders'][key].update(native_spec=paper_spec, price_source=PUBLIC_PAPER)
        self._change(apply)

    def finish(self, order_id):
        def apply(tape):
            tape['orders'][order_id]['venue_state'] = 'TERMINAL'
        self._change(apply)

    def fill(self, order_id, qty, *, price=None, trade_id=None, terminal=False, now=None, book_at=None):
        return self._record_fill(order_id, qty, price=price, trade_id=trade_id, terminal=terminal, now=now,
                                 verify_execution_bound=True, book_at=book_at)

    def observe_external_fill(self, order_id, qty, *, price, trade_id=None, terminal=False, now=None):
        """Record an authoritative fault-injection fact without treating it as a permitted match."""
        return self._record_fill(order_id, qty, price=price, trade_id=trade_id, terminal=terminal, now=now,
                                 verify_execution_bound=False)

    def _record_fill(self, order_id, qty, *, price, trade_id, terminal, now, verify_execution_bound, book_at=None):
        def apply(tape):
            order = tape['orders'][order_id]
            amount = d(qty)
            native_price = d(order['limit_price'] if price is None else price)
            if order['venue_state'] != 'WORKING' or not 0 < amount <= d(order['quantity']) - d(order['cumulative']):
                raise PlanError('模拟成交数量不符合脚本订单')
            if verify_execution_bound and tape.get('terminal'):
                limit = d(order['limit_price'])
                proof = order.get('sell_execution_bound')
                fits = (ZERO < native_price <= limit if order['side'] == 'BUY' else
                        proof is not None and limit <= native_price <= d(proof['price']))
                if not fits:
                    raise PlanError('模拟撮合拒绝超出限价或订单有效期价格上界的成交')
            role = 'MAKER' if order['policy'] == 'MAKER' else 'TAKER'
            fee = amount * native_price * d(order['fx']) * (Decimal('.0002') if role == 'MAKER' else Decimal('.0005'))
            event = dict(order_id=order_id, trade_id=trade_id or uuid4().hex, qty=str(amount), price=str(native_price),
                         fee=str(fee), fee_currency='USDT', liquidity=role, time=time() if now is None else now)
            if book_at is not None and order.get('price_source') == PUBLIC_PAPER:
                event.update(price_source=PUBLIC_PAPER, book_at=float(book_at))
                order['last_book_at'] = event['book_at']
            order['cumulative'] = str(d(order['cumulative']) + amount)
            if terminal or d(order['cumulative']) == d(order['quantity']):
                order['venue_state'] = 'TERMINAL'
            tape['fills'].append(event)
            return dict(event)
        return self._change(apply)

    def snapshot(self, plan, now, *, accounts=None, external=None, tape=None):
        def fence(tape):
            if not tape['connected'] or tape['plan'] != plan['id']:
                return None
            absent = {key for key, order in plan['orders'].items()
                      if key not in tape['orders'] and order['venue_order_id'] is None}
            # Report absence only after fencing the same ID against every
            # possible replay accept, under the tape's SQLite write lock.
            tape['absent'] = sorted(absent | set(tape['absent']))
            return deepcopy(tape)

        if plan['orders']:
            tape = self._change(fence)
        elif tape is None:
            tape = self.data
        if tape is not None and (not tape['connected'] or tape['plan'] != plan['id']):
            tape = None
        if tape is None:
            return Snapshot(plan['id'], now, {}, {}, complete=False)
        orders = tape['orders']
        reports = tuple(OrderReport(key, order['venue_state'], d(order['cumulative']), order['venue_order_id'])
                        for key, order in orders.items())
        reports += tuple(OrderReport(key, 'NOT_SENT', ZERO, absence_confirmed=True) for key, order in plan['orders'].items()
                         if key in tape['absent'] and order['venue_order_id'] is None)
        positions = dict(A=ZERO, B=ZERO)
        for fill in tape['fills']:
            order = orders[fill['order_id']]
            positions[order['leg']] += direction(order['side']) * d(fill['qty'])
        for leg, delta in (external or {}).items():
            positions[leg] += d(delta)
        if accounts is None:
            accounts = {leg: Account(Decimal(10000), max(ZERO, Decimal(1) + positions[leg]), Decimal(100000),
                                     abs(positions[leg]) * 50000, ZERO, positions[leg]) for leg in LEGS}
        return Snapshot(tape['plan'], now, positions, accounts, reports, tuple(tape['fills']))


def books_for(plan, now, scenario='normal', *, execution_bounds=None):
    books = {}
    bounds = execution_bounds or {}
    for leg, info in plan['legs'].items():
        price = Decimal(50000 if leg == 'A' else 50800)
        side = info['side'] if plan['phase'] == 'OPEN' else reverse(info['side'])
        if scenario == 'adverse':
            price += direction(side) * 1600
        size = Decimal('.0004') if scenario == 'thin' else Decimal('.0100')
        quote_ccy = info['symbol'].split('/')[1]
        fx_at = now if quote_ccy != 'USDT' else None  # Explicit 1.00 fixture conversion for demonstration only.
        books[leg] = Book(bids=((price - 5, size), (price - 20, size)), asks=((price + 5, size), (price + 20, size)),
                          observed_at=now - 60 if scenario == 'stale' else now, step='.00001', tick='.01',
                          min_qty='.00001', min_notional='1', fx='1', fx_at=fx_at,
                          sell_execution_bound=bounds.get(leg))
    return books


def market_view(plan, books, now):
    result = dict(open_bp=None, close_bp=None, suggested_close_floor_bp=None)
    if plan is None:
        return result
    try:
        for book in books.values():
            book.validate(now)
        for phase, name in (('OPEN', 'open_bp'), ('CLOSE', 'close_bp')):
            sides = {leg: data['side'] if phase == 'OPEN' else reverse(data['side']) for leg, data in plan['legs'].items()}
            quantity = min(Decimal('.001'), *(sum(level[1] for level in
                (books[leg].asks if sides[leg] == 'BUY' else books[leg].bids)) for leg in LEGS))
            prices = {side: quote(books[leg], side, quantity).average_usdt for leg, side in sides.items()}
            result[name] = str((prices['SELL'] / prices['BUY'] - 1) * 10000)
        result['suggested_close_floor_bp'] = result['close_bp']
    except (AttributeError, ValueError):
        return dict(open_bp=None, close_bp=None, suggested_close_floor_bp=None)
    return result


class Simulation:
    def __init__(self, directory, clock=time):
        self.directory = Path(directory)
        self.engine = Engine(self.directory / 'plan-lab.sqlite3', clock)
        self.venue = ReplayVenue(self.directory / 'venue-fixture.sqlite3')
        self.clock = clock

    def sync(self):
        plan = self.engine.read()['plan']
        if plan is None or plan['status'] in ('DRAFT', 'COMPLETE'):
            return False
        self.venue.bind(plan)
        return self.engine.reconcile(self.venue.snapshot(plan, self.clock()))

    def simulate(self, scenario):
        plan = self.engine.read()['plan']
        if plan is None or plan['status'] in ('DRAFT', 'COMPLETE'):
            raise PlanError('请先确认一个模拟计划')
        self.venue.bind(plan)
        if scenario == 'disconnect':
            self.venue.set_conditions(connected=False)
            self.engine.disconnect()
            return
        if scenario == 'restore':
            self.venue.set_conditions(connected=True, market='normal')
            self.sync()
            return
        if scenario in ('adverse', 'stale', 'thin'):
            self.venue.set_conditions(market=scenario)
            return
        if not self.venue.data['connected']:
            raise PlanError('模拟连接已断开，先恢复并重新对账')
        if scenario == 'funding':
            now = self.clock()
            self.engine.cashflow(event=dict(id=uuid4().hex, leg='B', kind='FUNDING', amount_usdt='0.24', rate_bp='1.2', time=now),
                coverage=dict(FUNDING=True, BORROW=True, OTHER=True),
                prediction=dict(A=None, B=dict(rate_bp='0.8', amount_usdt='0.16', next_at=now + 28800)))
            return
        if scenario not in ('advance', 'first_partial', 'hedge_partial', 'late_cancel', 'unknown_submit', 'duplicate'):
            raise PlanError('未知的本地回放情景')
        if scenario == 'duplicate':
            if self.venue.data['fills']:
                self.engine.on_fill(self.venue.data['fills'][-1])
            return
        if not self.sync():
            return
        plan = self.engine.read()['plan']
        books = books_for(plan, self.clock(), self.venue.data['market'])
        command = self.engine.step(books)
        if command and command['action'] == 'CANCEL':
            key = command['id']
            if scenario == 'late_cancel':
                order = self.venue.data['orders'][key]
                residual = d(order['quantity']) - d(order['cumulative'])
                if residual:
                    self.venue.fill(key, residual, terminal=True, now=self.clock())
            self.venue.finish(key)
            self.sync()
        elif command:
            self.venue.accept(command)
            if scenario == 'unknown_submit':
                self.engine.disconnect('注入：模拟交易所已接受，本地未收到回报')
                self.venue.set_conditions(connected=False)
                return
            if command['policy'] == 'IOC':
                self._script_fill(command['id'], scenario)
            self.sync()
        else:
            pending = next((o for o in self.venue.data['orders'].values() if o['venue_state'] == 'WORKING'), None)
            blocked_open = plan['phase'] == 'OPEN' and (plan['paused'] or plan['end_open'])
            if pending and self.venue.data['market'] == 'normal' and not blocked_open:
                self._script_fill(pending['id'], scenario)
                self.sync()

    def _script_fill(self, order_id, scenario):
        order = self.venue.data['orders'][order_id]
        qty = d(order['quantity']) - d(order['cumulative'])
        if ((scenario == 'first_partial' and order['role'] == 'FIRST') or
                (scenario == 'hedge_partial' and order['role'] == 'HEDGE')):
            qty = (qty / 2 // Decimal('.00001')) * Decimal('.00001')
        if qty:
            self.venue.fill(order_id, qty, terminal=order['policy'] == 'IOC', now=self.clock())
        else:
            self.venue.finish(order_id)
