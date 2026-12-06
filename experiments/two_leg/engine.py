"""Cross-leg decisions and durable plan facts. Native execution stays outside this module."""
from dataclasses import replace
from copy import deepcopy
from decimal import localcontext
from time import time
from uuid import uuid4

from . import market
from .model import (
    PRIVATE_CAPTURE_SOURCE,
    CAP, LEGS, LEVERAGE_CAP, ZERO, Account, OrderReport, PlanError, Snapshot, amount, direction,
    other, parse_plan, parse_rules, reverse, timestamp,
)
from .store import Store

d = market.decimal
MAX_AGE = 5
MANUAL_AFTER = 120
TERMINAL_TRANCHE_MAX = d('1000000000000')


def _live(order):
    return order['state'] != 'TERMINAL'


def _record(state, now, kind, message, **details):
    state['events'].append(dict(time=now, type=kind, message=message, **details))


def _wait(plan, reason, status=None):
    plan['reason'] = reason
    if status is not None:
        plan['status'] = status


def _policy(plan):
    return plan['opening'] if plan['phase'] == 'OPEN' else plan['closing']


def _sides(plan):
    return {leg: info['side'] if plan['phase'] == 'OPEN' else reverse(info['side']) for leg, info in plan['legs'].items()}


def _remaining_budget(plan):
    budget = plan['budgets'][plan['phase']]
    return d(budget['cap']) - d(budget['used']) - d(budget['reserved'])


def _group_orders(plan):
    return [plan['orders'][key] for key in plan['group']['orders']]


def _active_close(plan):
    terminal = plan.get('terminal')
    return None if not terminal else terminal['closes'].get(terminal['active_close_id'])


def _tranche(plan):
    close = _active_close(plan) if plan['phase'] == 'CLOSE' else None
    return d(close['tranche_usdt'] if close else plan['tranche_usdt'])


def _group_cap(plan, leg):
    group = plan['group']
    return d(group['limit_a_usdt'] if leg == 'A' else group.get('limit_b_usdt', _tranche(plan)))


def _open_remaining(plan):
    used = sum((d(value) for value in plan['terminal']['used_open_usdt'].values()), ZERO)
    return max(ZERO, d(plan['target_usdt']) - used)


def _group_notional_remaining(plan):
    if not plan.get('terminal') or plan['phase'] != 'OPEN':
        return None
    active = [order for order in _group_orders(plan) if _live(order)]
    if any('bound_price_usdt' not in order or order['side'] == 'SELL' and not order.get('sell_execution_bound')
           for order in active):
        return ZERO  # An old in-flight sell without proof cannot reserve a bounded amount.
    reserved = sum(((d(order['quantity']) - d(order['filled_qty'])) * d(order['bound_price_usdt'])
                    for order in active), ZERO)
    return max(ZERO, _open_remaining(plan) - reserved)


def _require_sell_scope(plan, leg, book):
    proof = book.sell_execution_bound
    if proof is None or not proof.matches(plan['legs'][leg]) or proof.price < book.bids[0][0]:
        raise PlanError(f'{leg} 腿缺少与交易账户和市场匹配的订单有效期卖出上界')


def _execution_alert(state, plan, now, reason):
    group = plan['group']
    if plan['risk_halt']:
        return
    group['first_frozen'] = True
    plan['risk_halt'] = True
    _record(state, now, 'ALERT', reason, plan=plan['id'], group=group['id'])


def _group_wait_alert(state, plan, now):
    group = plan['group']
    since = group['unpaired_since']
    waited = since is not None and now - since >= MANUAL_AFTER
    if waited and not group['alerted']:
        group['alerted'] = True
        _record(state, now, 'ALERT', '配平等待超过 120 秒，冻结首腿并提示人工处理',
                plan=plan['id'], group=group['id'])
    return waited


def _stop_open(state, plan, now, status, reason):
    intent = plan['terminal']['open']
    if intent['stop'] is None:
        intent.update(stop=status, stop_reason=reason, stopped_at=now)
        _record(state, now, status, reason, plan=plan['id'])
    plan['end_open'] = True


def _finish_close(state, plan, close, now, status):
    close.update(state=status, finished_at=now)
    if status == 'HEDGED':
        close['reason'] = '已确认完成本次平仓数量'
        # The current step has required fresh reconciliation and settled the last group.
        if all(d(qty) == ZERO for qty in plan['position_base'].values()):
            close['completion_reconciled_at'] = plan['sync_at']
    _record(state, now, status, close['reason'], plan=close['id'], position=plan['id'])
    plan['terminal']['active_close_id'] = None
    plan.update(phase='OPEN', closing=None)
    _wait(plan, '持仓仍可独立管理' if any(d(qty) for qty in plan['position_base'].values()) else None,
          'HOLDING' if any(d(qty) for qty in plan['position_base'].values()) else 'COMPLETE')


def _spot_sell_below_minimum(plan, sides, books, quantity_caps):
    return next((leg for leg in LEGS if plan['legs'][leg]['product'] == 'SPOT' and sides[leg] == 'SELL'
                 and any(market.minimum_check(books[leg], quantity_caps[leg], books[leg].bids[0][0]))), None)


def _funding_gate(plan, funding, now):
    missing = []
    for leg, threshold in plan['terminal']['open']['funding_min'].items():
        item = funding.get(leg)
        if (not item or item.get('stale') or item.get('rate') is None or item.get('observed_at') is None or
                item.get('next_at') is None or item['next_at'] <= now or not 0 <= now - item['observed_at'] <= 120):
            missing.append(leg)
        elif d(item['rate']) < d(threshold):
            return 'CANCEL', f'{leg} 腿原始资金费率已低于计划条件'
    return ('WAIT', f'{"、".join(missing)} 腿的原始资金费数据缺失或已过期') if missing else (None, None)


def _funding_origin(row):
    facts = dict(row, amount_usdt=None)
    for field in ('amount_native', 'rate_bp'):
        if facts.get(field) is not None:
            facts[field] = d(facts[field])
    return facts


class Engine:
    def __init__(self, path, clock=time, *, reconciliation_source='OFFLINE_REPLAY'):
        if reconciliation_source not in {'OFFLINE_REPLAY', PRIVATE_CAPTURE_SOURCE}:
            raise PlanError('不支持的离线对账来源')
        self.reconciliation_source = reconciliation_source
        self.store = Store(path)
        self.clock = clock
        self.instance = uuid4().hex

    def read(self):
        return self.store.read()

    def _change(self, mutate):
        with localcontext() as context:
            context.prec = market.CALC_PRECISION
            return self.store.change(mutate)

    def save_draft(self, raw, *, terminal_id=None, funding_min=None, market_source=None):
        now = timestamp(self.clock())
        if type(raw) is not dict:
            raise PlanError('计划参数格式无效')
        editing_id = raw.get('id')
        spec = parse_plan({key: value for key, value in raw.items() if key != 'id'}, now,
                          max_tranche=TERMINAL_TRANCHE_MAX if terminal_id else CAP)

        def apply(state):
            previous = state['plan']
            editing = editing_id is not None
            if editing and (previous is None or previous['id'] != editing_id or previous['status'] != 'DRAFT'):
                raise PlanError('仅能修改当前草案')
            if not editing and previous and previous['status'] != 'COMPLETE':
                raise PlanError('当前已有未结束的计划，持仓也占用名额')
            if previous and previous['status'] == 'COMPLETE':
                state['history'].append(previous)
            plan_id = previous['id'] if editing else terminal_id or uuid4().hex
            state['plan'] = dict(**spec, id=plan_id, status='DRAFT', phase='OPEN', closing=None,
                group=None, orders={}, fills=[], cashflows=[], funding_prediction=None,
                position_base={key: '0' for key in LEGS}, matched_open_usdt='0', matched_close_usdt='0',
                budgets={name: dict(cap='0', used='0', reserved='0') for name in ('OPEN', 'CLOSE')},
                paused=False, end_open=False, reason=None, accounts={}, sync_at=None, sync_instance=None, sync_floor=None,
                needs_sync=True, confirmed_at=None, cashflow_coverage={}, risk_halt=False)
            if terminal_id is not None:
                state['plan']['terminal'] = dict(
                    open=dict(created_at=now, revision=1, stop=None, stop_reason=None, stopped_at=None,
                              funding_min={} if funding_min is None else funding_min),
                    closes={}, active_close_id=None, used_open_usdt={leg: '0' for leg in LEGS})
                if market_source is not None:
                    state['plan']['terminal']['market_source'] = market_source
            _record(state, now, 'DRAFT', '修改模拟计划草案' if editing else '创建模拟计划草案', plan=plan_id)
            return plan_id

        return self.store.change(apply)

    def action(self, plan_id, action, *, confirm, closing=None, budget_usdt=None):
        if confirm is not True:
            raise PlanError('请明确确认模拟操作')

        def apply(state):
            now = timestamp(self.clock())
            p = self._plan(state, plan_id)
            if action == 'CONFIRM':
                if p['status'] != 'DRAFT':
                    if p['confirmed_at'] is not None:
                        return
                    raise PlanError('仅草案可以确认')
                if p['expires_at'] is not None and now >= p['expires_at']:
                    raise PlanError('计划有效期已结束')
                p['confirmed_at'] = now
                p['budgets']['OPEN']['cap'] = p['opening']['rescue_usdt']
                self._invalidate(p, now)
                _wait(p, '等待首次完整对账', 'WAIT_OPEN')
            elif action == 'CLOSE' and p['closing'] is not None:
                if parse_rules(closing) != p['closing']:
                    raise PlanError('已确认平仓参数，重复操作不能修改风险预算')
                return
            elif p['status'] in ('DRAFT', 'COMPLETE'):
                raise PlanError('计划当前阶段不能进行该操作')
            elif action == 'PAUSE' and p['phase'] == 'OPEN':
                p['paused'] = True
            elif action == 'RESUME' and p['phase'] == 'OPEN' and not p['end_open']:
                p['paused'] = False
            elif action == 'END_OPEN' and p['phase'] == 'OPEN':
                p['end_open'] = True
            elif action == 'CLOSE':
                p['closing'] = parse_rules(closing)
                p['budgets']['CLOSE']['cap'] = p['closing']['rescue_usdt']
                p['end_open'] = True
            elif action == 'BUDGET':
                budget = p['budgets'][p['phase']]
                new = amount(budget_usdt)
                if new < d(budget['used']) + d(budget['reserved']):
                    raise PlanError('新预算不能低于已用加预留金额')
                old = budget['cap']
                budget['cap'] = str(new)
                _policy(p)['rescue_usdt'] = str(new)
                _record(state, now, 'BUDGET', f'{p["phase"]} 阶段模拟预算 {old} → {new}', plan=p['id'])
                return
            else:
                raise PlanError('当前阶段不支持该操作')
            names = {'CONFIRM': '确认模拟开仓', 'PAUSE': '暂停开仓', 'RESUME': '恢复等待开仓',
                     'END_OPEN': '结束开仓并处理存量风险', 'CLOSE': '确认反向平仓参数，先核对存量订单'}
            _record(state, now, action, names[action], plan=p['id'])

        self.store.change(apply)

    def cashflow(self, *, event, coverage=None, prediction=None):
        now = timestamp(self.clock())

        def apply(state):
            p = self._plan(state)
            if p['status'] == 'DRAFT' or event['leg'] not in LEGS or event['kind'] not in ('FUNDING', 'BORROW', 'OTHER'):
                raise PlanError('该计划或现金流类型不能记账')
            key = event['id']
            if type(key) is not str or not key:
                raise PlanError('现金流缺少唯一编号')
            actual = event.get('amount_usdt')
            converted = None if actual is None else d(actual)
            rate = event.get('rate_bp')
            row = dict(id=key, leg=event['leg'], kind=event['kind'], time=timestamp(event['time']),
                       amount_usdt=None if converted is None else str(converted),
                       rate_bp=None if rate is None else str(d(rate)))
            native = event.get('amount_native')
            currency = event.get('currency')
            if native is not None or currency is not None:
                if (row['kind'] != 'FUNDING' or native is None or type(currency) is not str
                        or not currency.isascii() or not currency.isalnum() or currency != currency.upper()
                        or len(currency) > 20):
                    raise PlanError('原币资金费账单无效')
                row.update(amount_native=format(d(native), 'f'), currency=currency)
            prior = next((item for item in p['cashflows'] if (item['leg'], item['kind'], item['id']) ==
                          (row['leg'], row['kind'], key)), None)
            if prior is not None:
                if prior == row:
                    return
                if row['kind'] != 'FUNDING' or _funding_origin(prior) != _funding_origin(row):
                    raise PlanError('相同现金流编号出现冲突')
                previous = prior['amount_usdt']
                if converted == (None if previous is None else d(previous)):
                    return
                if native is None:
                    raise PlanError('相同现金流编号出现冲突')
                if converted is None:
                    return
                if previous is not None:
                    raise PlanError('相同现金流编号出现换算冲突')
                prior['amount_usdt'] = row['amount_usdt']
            else:
                p['cashflows'].append(row)
            if coverage is not None:
                if set(coverage) - {'FUNDING', 'BORROW', 'OTHER'} or any(type(flag) is not bool for flag in coverage.values()):
                    raise PlanError('现金流覆盖范围无效')
                p['cashflow_coverage'].update(coverage)
            if prediction is not None:
                p['funding_prediction'] = prediction
            _record(state, now, 'CASHFLOW', f'{row["leg"]} 腿记录 {row["kind"]} 实际流水', plan=p['id'])

        self._change(apply)

    def funding_ledger_status(self, leg, status):
        if leg not in LEGS or status not in {
            'PENDING_ATTRIBUTION', 'PENDING_FX', 'PENDING_SOURCE', 'WINDOW_RECORDED', 'NO_SETTLEMENT',
        }:
            raise PlanError('资金费账单状态无效')

        def apply(state):
            plan = self._plan(state)
            plan.setdefault('funding_ledger', {})[leg] = status

        self._change(apply)

    @staticmethod
    def _plan(state, plan_id=None):
        plan = state['plan']
        if plan is None or (plan_id is not None and plan['id'] != plan_id):
            raise PlanError('计划不存在')
        return plan

    def disconnect(self, reason='连接中断或订单结果未知，等待权威对账'):
        def apply(state):
            now = timestamp(self.clock())
            p = self._plan(state)
            self._freeze(state, p, now, reason)

        self.store.change(apply)

    def pause_on_dispatch_denial(self, order_id, reason):
        """Hold new dispatch after a verified local rejection; keep the order pending reconciliation."""
        if type(reason) is not str or not 1 <= len(reason) <= 200 or any(ord(char) < 32 for char in reason):
            raise PlanError('本地派单拒绝原因无效')

        def apply(state):
            now = timestamp(self.clock())
            p = self._plan(state)
            order = p['orders'].get(order_id)
            if (not p.get('terminal') or order is None or order['state'] != 'PENDING' or
                    not p['group'] or order['group'] != p['group']['id']):
                raise PlanError('本地拒绝回报不属于当前待核对委托')
            group = p['group']
            if group.get('dispatch_denied_order') == order_id:
                return
            group['dispatch_denied_order'] = order_id
            intent = _active_close(p) if p['phase'] == 'CLOSE' else p
            intent.update(paused=True, dispatch_denial_reason=reason)
            self._invalidate(p, now)
            _wait(p, reason)
            _record(state, now, 'DISPATCH_DENIED', reason, plan=order['terminal_plan_id'], order=order_id)

        self._change(apply)

    @staticmethod
    def _invalidate(p, now):
        p['needs_sync'] = True
        old = p.get('sync_floor')
        p['sync_floor'] = now if old is None else max(old, now)

    def _freeze(self, state, p, now, reason):
        self._invalidate(p, now)
        _wait(p, reason)
        _record(state, now, 'FREEZE', reason, plan=p['id'])

    def _apply_facts(self, apply, then=None):
        def atomic(state):
            now = timestamp(self.clock())
            prior = deepcopy(self._plan(state))
            events_count = len(state['events'])
            try:
                result = apply(state, now)
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
                state['plan'] = prior
                del state['events'][events_count:]
                reason = str(exc) if isinstance(exc, ValueError) else '权威事实格式无效'
                self._freeze(state, prior, now, '对账未通过：' + reason)
                return False
            return result if then is None else then(state)

        return self._change(atomic)

    def _fresh(self, p, now):
        return (not p['needs_sync'] and p['sync_instance'] == self.instance and
                p['sync_at'] is not None and 0 <= now - p['sync_at'] <= MAX_AGE)

    def reconcile(self, frame: Snapshot) -> bool:
        return self._apply_facts(self._reconcile(frame))

    def reconcile_and_step(self, frame, books, *, funding=None):
        """Commit the checked snapshot and any new intent before dispatch."""
        step = self._step(books, funding)

        def after_reconciliation(state):
            return step(state), self._plan(state)

        return self._apply_facts(self._reconcile(frame), after_reconciliation)

    def _reconcile(self, frame):
        def apply(state, now):
            p = self._plan(state)
            if type(frame) is not Snapshot or frame.source != self.reconciliation_source or frame.complete is not True:
                raise PlanError('需要完整的离线权威快照')
            if frame.plan_id != p['id']:
                raise PlanError('对账快照不属于当前计划')
            observed = timestamp(frame.observed_at)
            if not 0 <= now - observed <= MAX_AGE or (p['sync_at'] is not None and observed <= p['sync_at']):
                raise PlanError('对账快照已过期或重复')
            if p.get('sync_floor') is not None and observed <= p['sync_floor']:
                raise PlanError('对账快照早于最近委托、成交或断线，不能核销未知状态')
            if set(frame.accounts) != set(LEGS) or set(frame.positions) != set(LEGS):
                raise PlanError('双腿仓位或账户数据缺失')
            if any(type(a) is not Account for a in frame.accounts.values()):
                raise PlanError('账户快照格式无效')
            accounts = {leg: frame.accounts[leg].normalized() for leg in LEGS}
            reports = {}
            for report in frame.orders:
                if type(report) is not OrderReport or report.order_id in reports or report.order_id not in p['orders']:
                    raise PlanError('对账出现陌生或重复的订单')
                reports[report.order_id] = report
            group = p['group']
            required = {key for key, order in p['orders'].items() if _live(order)}
            if group is not None and (p['sync_instance'] != self.instance or group.get('operator_return_at') is not None):
                required.update(group['orders'])
            if not required <= reports.keys():
                raise PlanError('存在未核实的委托或撤单结果')
            late = {key for key, r in reports.items() if r.state == 'TERMINAL'
                    and d(r.cumulative_qty) > d(p['orders'][key]['filled_qty'])}
            fills_index = {(row['leg'], row['trade_id']): row for row in p['fills']}
            for fill in frame.fills:
                self._apply_fill(state, p, fill, now, late=late, from_snapshot=True, fills_index=fills_index)
            for order_id, report in reports.items():
                self._apply_report(p, p['orders'][order_id], report)
            if any(d(frame.positions[leg]) != d(p['position_base'][leg]) for leg in LEGS):
                raise PlanError('检测到外部仓位变化或缺少成交，暂停新增风险')
            p.update(accounts=accounts, sync_at=observed, sync_instance=self.instance, needs_sync=False)
            if p['reason'] is not None and p['reason'].startswith('对账未通过'):
                p['reason'] = None
            check_at = group.get('operator_check_at') if group is not None else None
            if check_at is not None and observed > check_at and reports.keys() >= set(group['orders']):
                group.pop('operator_check_at')
                group['operator_checked_at'] = observed
                close = _active_close(p) if p['phase'] == 'CLOSE' else None
                _record(state, now, 'ORIGINAL_CHECKED', '本组原委托与成交已按最新快照核对',
                        plan=close['id'] if close is not None else p['id'], group=group['id'])
            return True

        return apply

    @staticmethod
    def _release(p, order, value):
        budget = p['budgets'][order['phase']]
        release = min(value, d(order['reservation_usdt']))
        order['reservation_usdt'] = str(d(order['reservation_usdt']) - release)
        budget['reserved'] = str(d(budget['reserved']) - release)

    def _apply_report(self, p, order, report):
        cumulative = amount(report.cumulative_qty)
        if cumulative != d(order['filled_qty']):
            raise PlanError('订单累计量与成交记录不一致')
        state = report.state
        if state == 'NOT_SENT':
            already_absent = order['state'] == 'TERMINAL' and order['venue_order_id'] is None
            if ((order['state'] != 'PENDING' and not already_absent) or cumulative or report.venue_order_id is not None
                    or report.absence_confirmed is not True):
                raise PlanError('已受理订单不能标为未发送')
            state = 'TERMINAL'
        elif state in ('WORKING', 'TERMINAL'):
            if type(report.venue_order_id) is not str or not report.venue_order_id:
                raise PlanError('订单缺少权威交易所编号')
            previous = order['venue_order_id']
            if (previous is not None and previous != report.venue_order_id) or (
                    order['state'] == 'TERMINAL' and (previous is None or state == 'WORKING')):
                raise PlanError('订单编号或终态发生冲突')
            if previous is None and any(item['id'] != order['id'] and item['leg'] == order['leg'] and
                   item['venue_order_id'] == report.venue_order_id for item in p['orders'].values()):
                raise PlanError('同一腿的交易所订单编号不能绑定两笔委托')
            order['venue_order_id'] = report.venue_order_id
        else:
            raise PlanError('订单状态未知')
        order['state'] = state
        if state == 'TERMINAL':
            self._release(p, order, d(order['reservation_usdt']))

    def on_fill(self, fill):
        def apply(state, now):
            p = self._plan(state)
            return self._apply_fill(state, p, fill, now)

        return self._apply_facts(apply)

    def _apply_fill(self, state, p, raw, now, *, late=(), from_snapshot=False, fills_index=None):
        order = p['orders'].get(raw.get('order_id'))
        trade_id = raw.get('trade_id')
        if order is None or type(trade_id) is not str or not 1 <= len(trade_id) <= 100:
            raise PlanError('成交无法匹配本计划的订单')
        qty, price = amount(raw['qty']), amount(raw['price'])
        if qty <= 0 or price <= 0:
            raise PlanError('成交价格或数量无效')
        liquidity = raw.get('liquidity')
        if liquidity not in (None, 'MAKER', 'TAKER'):
            raise PlanError('成交的流动性角色无效')
        fee = raw.get('fee')
        fee_currency = raw.get('fee_currency')
        fee_usdt = raw.get('fee_usdt')
        leg = p['legs'][order['leg']]
        if fee is not None:
            fee = d(fee)
            if fee_usdt is None and fee_currency in ('USDT', leg['symbol'].split('/')[1]):
                fee_usdt = fee if fee_currency == 'USDT' else fee * d(order['fx'])
            if fee_usdt is None and fee_currency == leg['symbol'].split('/')[0]:
                fee_usdt = fee * price * d(order['fx'])
        price_usdt = price * d(order['fx'])
        fact = dict(order_id=order['id'], trade_id=trade_id, phase=order['phase'], leg=order['leg'],
                    qty=str(qty), price=str(price), price_usdt=str(price_usdt), side=order['side'],
                    fee=None if fee is None else str(fee), fee_currency=fee_currency,
                    fee_usdt=None if fee_usdt is None else str(d(fee_usdt)), liquidity=liquidity,
                    time=timestamp(raw.get('time', now)))
        limit_breach = direction(order['side']) * (price - d(order['limit_price'])) > ZERO
        sell_proof = order.get('sell_execution_bound')
        ceiling_breach = sell_proof is not None and price > d(sell_proof['price'])
        if p.get('terminal'):
            fact['terminal_plan_id'] = order['terminal_plan_id']
            if raw.get('price_source') == market.PUBLIC_PAPER:
                fact.update(price_source=market.PUBLIC_PAPER, book_at=timestamp(raw['book_at']))
            if limit_breach or ceiling_breach:
                fact['price_bound_violation'] = True
        fact_key = order['leg'], trade_id
        prior = (fills_index.get(fact_key) if fills_index is not None else next(
            (row for row in p['fills'] if (row['leg'], row['trade_id']) == fact_key), None))
        if prior is not None:
            numerical = ('qty', 'price', 'price_usdt', 'fee', 'fee_usdt')
            def normalized(row):
                return {key: (d(value) if key in numerical and value is not None else value)
                        for key, value in row.items() if key != 'time'}
            if normalized(prior) != normalized(fact):
                raise PlanError('重复成交编号的经济字段冲突')
            return False
        group = p['group']
        if group is None or group['id'] != order['group'] or (not _live(order) and order['id'] not in late):
            raise PlanError('已确认结束的执行组出现额外成交')
        if qty + d(order['filled_qty']) > d(order['quantity']):
            raise PlanError('成交数量超出原委托')
        if limit_breach and not p.get('terminal'):
            raise PlanError('成交价超出原有限价保护')
        if fact.get('price_bound_violation'):
            _execution_alert(state, p, now, '权威成交超出原单价格上界，保留成交并冻结新增风险')
        order['filled_qty'] = str(qty + d(order['filled_qty']))
        leg_id = order['leg']
        p['position_base'][leg_id] = str(d(p['position_base'][leg_id]) + direction(order['side']) * qty)
        group['value'][leg_id] = str(d(group['value'][leg_id]) + price_usdt * qty)
        cap = _group_cap(p, leg_id)
        if p.get('terminal'):
            if order['phase'] == 'OPEN':
                used = p['terminal']['used_open_usdt']
                used[leg_id] = str(d(used[leg_id]) + price_usdt * qty)
            else:
                close = _active_close(p)
                if not close or close['id'] != order['terminal_plan_id']:
                    raise PlanError('平仓成交与当前授权不匹配')
                closed = d(close['closed_quantity'][leg_id]) + qty
                if closed > d(close['quantity']):
                    raise PlanError('成交超过本次平仓授权数量')
                close['closed_quantity'][leg_id] = str(closed)
        exceeds_total = (p.get('terminal') and order['phase'] == 'OPEN' and
                         sum(d(value) for value in p['terminal']['used_open_usdt'].values()) > d(p['target_usdt']))
        reported = p['risk_halt'] if p.get('terminal') else group.get('first_frozen')
        if (d(group['value'][leg_id]) > cap or exceeds_total) and not reported:
            _execution_alert(state, p, now, '实际成交金额超过授权上限，冻结首腿并保留成交事实')
        if order['role'] == 'FIRST':
            group['first_qty'] = str(d(group['first_qty']) + qty)
            group['unpaired_value'] = str(d(group['unpaired_value']) + price_usdt * qty)
        else:
            new_hedged = d(group['hedged_qty']) + qty
            if new_hedged > d(group['first_qty']):
                raise PlanError('配平成交超过首腿实际成交量')
            group['hedged_qty'] = str(new_hedged)
            original_value = qty * d(order['basis_usdt'])
            group['unpaired_value'] = str(max(ZERO, d(group['unpaired_value']) - original_value))
            reference = d(order['reference_usdt'])
            charge = max(ZERO, direction(order['side']) * (price_usdt - reference)) * qty
            reserve = d(order['reservation_usdt'])
            budget = p['budgets'][order['phase']]
            if charge > reserve or d(budget['used']) + charge > d(budget['cap']):
                if not p.get('terminal'):
                    raise PlanError('实际让价超出已预留授权')
                _execution_alert(state, p, now, '权威成交超出配平让价授权，保留成交并冻结新增风险')
            self._release(p, order, d(order['worst_charge_usdt']) * qty)
            budget['used'] = str(d(budget['used']) + charge)
            metric = 'matched_open_usdt' if order['phase'] == 'OPEN' else 'matched_close_usdt'
            p[metric] = str(d(p[metric]) + (price_usdt * qty if leg_id == 'A' else original_value))
        residual = d(group['first_qty']) - d(group['hedged_qty'])
        if residual == 0:
            group['unpaired_value'] = '0'
            group['unpaired_since'] = None
        elif group['unpaired_since'] is None:
            group['unpaired_since'] = now
        group['unpaired_qty'] = str(residual)
        p['fills'].append(fact)
        if fills_index is not None:
            fills_index[fact_key] = fact
        if not from_snapshot:
            self._invalidate(p, now)
        _record(state, now, 'FILL', f'{leg_id} 腿确认成交 {qty}', plan=p['id'], order=order['id'], trade=trade_id)
        return True

    def step(self, books, *, funding=None):
        return self._change(self._step(books, funding))

    def _step(self, books, funding):
        def apply(state):
            now = timestamp(self.clock())
            p = self._plan(state)
            funding_wait = False
            if p.get('terminal') and p['phase'] == 'OPEN' and not p['end_open']:
                if p['expires_at'] is not None and now >= p['expires_at']:
                    _stop_open(state, p, now, 'EXPIRED', '开仓有效期结束，停止新增并对账原单')
                elif p['confirmed_at'] is not None:
                    gate, reason = _funding_gate(p, funding or {}, now)
                    if gate == 'CANCEL':
                        _stop_open(state, p, now, 'CANCELED', reason)
                    elif gate == 'WAIT':
                        funding_wait = True
                        _wait(p, reason)
            if p['status'] in ('DRAFT', 'COMPLETE'):
                return None
            if not self._fresh(p, now):
                if not p['reason'] or not p['reason'].startswith('对账未通过'):
                    _wait(p, '等待完整、最新的订单和账户对账')
                return None
            if p['phase'] == 'OPEN' and p['expires_at'] is not None and now >= p['expires_at']:
                p['end_open'] = True
            if p['group'] is not None and self._operator_group_step(state, p, now):
                return None
            if p['group'] is not None and not any(_live(o) for o in _group_orders(p)) and not d(p['group']['unpaired_qty']):
                _record(state, now, 'GROUP_SETTLED', '本组订单终态与配平数量已核对', plan=p['id'], group=p['group']['id'])
                p['group'] = None
            if p['group'] is None:
                if p.get('terminal'):
                    if self._terminal_ready(state, p, now, funding_wait):
                        return self._start_group(state, p, books, now)
                    return None
                if p['phase'] == 'OPEN' and (p['end_open'] or d(p['matched_open_usdt']) >= d(p['target_usdt'])):
                    if p['closing'] is None:
                        _wait(p, '等待人工决定退出', 'HOLDING')
                        return None
                    p['phase'] = 'CLOSE'
                if p['phase'] == 'CLOSE' and not any(d(v) for v in p['position_base'].values()):
                    _wait(p, None, 'COMPLETE')
                    _record(state, now, 'COMPLETE', '两腿仓位归零，计划完成', plan=p['id'])
                    return None
                if p['phase'] == 'OPEN' and p['paused']:
                    _wait(p, '已暂停新增开仓', 'WAIT_OPEN')
                    return None
                return self._start_group(state, p, books, now)
            return self._continue_group(state, p, books, now, halt_for_funding=funding_wait)

        return apply

    @staticmethod
    def _operator_group_step(state, plan, now):
        """Hold dispatch for this group until a verified handoff."""
        group = plan['group']
        if group.get('operator_owner') != 'USER':
            return False
        _group_wait_alert(state, plan, now)
        return_at = group.get('operator_return_at')
        if return_at is not None and plan['sync_at'] > return_at:
            group.pop('operator_return_at')
            group.pop('operator_owner')
            _wait(plan, '本组已核对并交回系统处理')
            close = _active_close(plan) if plan['phase'] == 'CLOSE' else None
            _record(state, now, 'RETURNED_TO_SYSTEM', '本组原单复核后交回按策略处理',
                    plan=close['id'] if close is not None else plan['id'], group=group['id'])
        else:
            _wait(plan, '人工接管中，后台继续核对本组已有委托与成交')
        return True

    @staticmethod
    def _terminal_ready(state, p, now, funding_wait):
        close = _active_close(p)
        if p['phase'] == 'CLOSE':
            finished = all(d(close['closed_quantity'][leg]) >= d(close['quantity']) for leg in LEGS)
            if close['stop'] or finished:
                _finish_close(state, p, close, now, 'CANCELED' if close['stop'] else 'HEDGED')
                return False
            if close['paused']:
                _wait(p, close.get('dispatch_denial_reason') or '本次平仓已暂停', 'WAIT_CLOSE')
                return False
            return True
        if p['end_open'] or not _open_remaining(p):
            p['end_open'] = True
            if close and close['state'] == 'ACTIVE' and not close['stop']:
                p.update(phase='CLOSE', closing=close['closing'])
                if close['paused']:
                    _wait(p, close.get('dispatch_denial_reason') or '本次平仓已暂停', 'WAIT_CLOSE')
                    return False
                return True
            if close and close['state'] == 'ACTIVE' and close['stop']:
                _finish_close(state, p, close, now, 'CANCELED')
            position = any(d(qty) for qty in p['position_base'].values())
            _wait(p, (p['reason'] or '等待人工创建平仓计划') if position else p['terminal']['open']['stop_reason'],
                  'HOLDING' if position else 'COMPLETE')
            return False
        if p['paused']:
            _wait(p, p.get('dispatch_denial_reason') or '已暂停新增开仓', 'WAIT_OPEN')
            return False
        return not funding_wait

    def _valid_books(self, p, books, now, *, check_sell_scope=True):
        if type(books) is not dict or set(books) != set(LEGS):
            raise PlanError('缺少双腿完整盘口')
        sides = _sides(p)
        for leg in LEGS:
            book = books[leg]
            if not isinstance(book, market.Book):
                raise PlanError(f'{leg} 腿盘口格式无效')
            book.validate(now)
            if check_sell_scope and p.get('terminal') and sides[leg] == 'SELL':
                _require_sell_scope(p, leg, book)
            if p['legs'][leg]['symbol'].split('/')[1] != 'USDT' and book.fx_at is None:
                raise PlanError('缺少有效的非 USDT 换汇来源')
            if p['legs'][leg]['symbol'].split('/')[1] == 'USDT' and d(book.fx) != 1:
                raise PlanError('USDT 盘口换汇因子必须为 1')

    @staticmethod
    def _capacities(p, sides):
        cash_caps, qty_caps = {}, {}
        for leg in LEGS:
            a, info = p['accounts'][leg], p['legs'][leg]
            available = d(a['free_quote_usdt'])
            equity = d(a['equity_usdt'])
            gross = d(a['gross_usdt'])
            if d(a['leverage']) > LEVERAGE_CAP or equity <= 0 or gross > equity:
                raise PlanError('账户超过 1 倍杠杆或权益不足')
            qty_caps[leg] = None
            if p['phase'] == 'CLOSE':
                position = d(p['position_base'][leg])
                if position * direction(sides[leg]) > 0:
                    raise PlanError('平仓方向与已确认的实际剩余仓位不符')
                qty_caps[leg] = abs(position)
                close = _active_close(p)
                if close is not None:
                    remainder = max(ZERO, d(close['quantity']) - d(close['closed_quantity'][leg]))
                    qty_caps[leg] = min(qty_caps[leg], remainder)
                if info['product'] == 'PERP' and position:
                    native = d(a['native_position_base'])
                    if native * direction(sides[leg]) >= 0:
                        raise PlanError('合约减仓方向与权威仓位不符')
                    native_free = max(ZERO, abs(native) - d(a.get('pending_reduce_base', '0')))
                    qty_caps[leg] = min(qty_caps[leg], native_free)
            limit = _tranche(p) if p.get('terminal') else CAP
            if info['product'] == 'SPOT' and sides[leg] == 'SELL':
                free = d(a['free_base'])
                qty_caps[leg] = free if qty_caps[leg] is None else min(qty_caps[leg], free)
                cash_caps[leg] = limit  # A spot sale uses pre-funded base inventory.
            elif p['phase'] == 'CLOSE':
                cash_caps[leg] = limit if info['product'] == 'PERP' else available
            else:
                cash_caps[leg] = min(available, equity - gross)
        return cash_caps, qty_caps

    def _start_group(self, state, p, books, now):
        rules = _policy(p)
        status = 'WAIT_OPEN' if p['phase'] == 'OPEN' else 'WAIT_CLOSE'
        if p['risk_halt']:
            _wait(p, '实际成交异常，需人工复核，禁止创建新组', status)
            return None
        if not rules['floor_enabled'] and _remaining_budget(p) <= 0:
            _wait(p, '最低配平线关闭且没有可用的补救授权', status)
            return None
        sides = _sides(p)
        try:
            self._valid_books(p, books, now)
            cash, qty = self._capacities(p, sides)
            cap = _tranche(p)
            strict = bool(p.get('terminal'))
            max_cap = None if strict else CAP
            spot_leg = _spot_sell_below_minimum(p, sides, books, qty) if strict else None
            if spot_leg is not None:
                reason = '现货卖出等待已核验且可用的自有库存'
                close = _active_close(p) if p['phase'] == 'CLOSE' else None
                if close is not None:
                    requested = min(abs(d(p['position_base'][spot_leg])),
                                    d(close['quantity']) - d(close['closed_quantity'][spot_leg]))
                    book = books[spot_leg]
                    if any(market.minimum_check(book, requested, book.bids[0][0])):
                        reason = f'{spot_leg} 腿待平数量低于当前最小订单要求'
                _wait(p, reason, status)
                return None
            total_cash = None
            if p['phase'] == 'OPEN':
                if p.get('terminal'):
                    total_cash = _open_remaining(p)
                    minima = {leg: books[leg].min_notional * books[leg].fx for leg in LEGS}
                    if p['fills'] and total_cash < sum(minima.values()):
                        p['end_open'] = True
                        _wait(p, '两腿已配平，剩余授权金额低于最小交易额', 'HOLDING')
                        _record(state, now, 'HEDGED', p['reason'], plan=p['id'])
                        return None
                    if any(cash[leg] <= ZERO or cash[leg] < minima[leg] for leg in LEGS):
                        _wait(p, '交易所账户可用保证金或额度不足', status)
                        return None
                else:
                    cash['A'] = min(cash['A'], d(p['target_usdt']) - d(p['matched_open_usdt']))
            candidate = market.entry(books, sides, cash, qty, cap, d(rules['edge_bp']), now,
                                     max_cap=max_cap, total_cash=total_cash, require_sell_bound=strict,
                                     hedge_floor_bp=rules['floor_bp'] if strict else None)
        except ValueError as exc:
            _wait(p, str(exc), status)
            return None
        if candidate is None:
            _wait(p, '等待达到本阶段价差、深度、资金和最小订单条件', status)
            return None
        p['group'] = dict(id=uuid4().hex, first=candidate.first, phase=p['phase'], started_at=now,
                          target_qty=str(candidate.quantity), value=dict(A='0', B='0'), orders=[],
                          first_qty='0', hedged_qty='0', unpaired_qty='0', unpaired_value='0', unpaired_since=None,
                          limit_a_usdt=str(min(cap, cash['A'])) if p['phase'] == 'OPEN' else str(cap), alerted=False)
        if strict:
            if all(book.native_depth is not None for book in books.values()):
                p['terminal']['quantity_step'] = str(market._common_step(books['A'].step, books['B'].step))
            group = p['group']
            sell_leg = next(leg for leg in LEGS if sides[leg] == 'SELL')
            group['limit_a_usdt'] = str(min(cap, cash['A']))
            group['limit_b_usdt'] = str(min(cap, cash['B']))
            group['pair_sell_execution_bound'] = books[sell_leg].sell_execution_bound.record()
            group['entry_bound_usdt'] = {leg: str(value) for leg, value in candidate.reserved_usdt.items()}
            if candidate.hedge_buy_ceiling_usdt is not None:
                group['hedge_buy_ceiling_usdt'] = str(candidate.hedge_buy_ceiling_usdt)
        if total_cash is not None:
            p['group']['total_limit_usdt'] = str(total_cash)
        _record(state, now, 'GROUP', '创建单一串行执行组', plan=p['id'], group=p['group']['id'])
        return self._submit(state, p, candidate.first, sides[candidate.first], candidate.quotes[candidate.first],
                            candidate.policy, books[candidate.first], 'FIRST', now)

    def _cancel(self, state, p, order, now):
        if order['state'] != 'WORKING' or order['cancel_attempts'] >= 2:
            _wait(p, '等待撤单的权威结果，达到尝试上限时需人工处理', 'WAIT_HEDGE')
            return None
        order['cancel_attempts'] += 1
        order['state'] = 'CANCEL_PENDING'
        self._invalidate(p, now)
        _record(state, now, 'CANCEL', '请求撤销剩余首腿，等待最终结果', plan=p['id'], order=order['id'])
        return dict(action='CANCEL', id=order['id'], venue_order_id=order['venue_order_id'], leg=order['leg'])

    def _continue_group(self, state, p, books, now, *, halt_for_funding=False):
        group, sides = p['group'], _sides(p)
        first, residual = group['first'], d(group['unpaired_qty'])
        second = other(first)
        active = [order for order in _group_orders(p) if _live(order)]
        first_order = next((o for o in active if o['role'] == 'FIRST'), None)
        rules = _policy(p)
        if (first_order is not None and first_order['state'] == 'WORKING' and
                first_order['cancel_attempts'] >= 2 and not first_order.get('cancel_alerted')):
            first_order['cancel_alerted'] = True
            group['first_frozen'] = True
            _record(state, now, 'ALERT', '两次撤单后权威查询仍确认首腿挂单，保留委托并请人工处理',
                    plan=p['id'], group=group['id'], order=first_order['id'])
        close = _active_close(p) if p['phase'] == 'CLOSE' else None
        halt_first = (group.get('first_frozen', False) or (p['phase'] == 'OPEN' and (p['paused'] or p['end_open']))
                      or (close and (close['stop'] or close['paused'])) or halt_for_funding
                      or (not rules['floor_enabled'] and _remaining_budget(p) <= 0))
        waited = _group_wait_alert(state, p, now)
        if (p.get('terminal') and first_order is not None and first_order['side'] == 'SELL' and
                not first_order.get('sell_execution_bound')):
            halt_first = True
        if first_order is not None and (halt_first or waited) and (first_order['cancel_attempts'] == 0 or not residual):
            return self._cancel(state, p, first_order, now)
        if any(o['role'] == 'HEDGE' for o in active):
            _wait(p, '等待已发配平单的权威终态', 'WAIT_HEDGE')
            return None
        denial = (close or p).get('dispatch_denial_reason') if group.get('dispatch_denied_order') else None
        if denial and (close or p)['paused']:
            _wait(p, denial, 'WAIT_HEDGE')
            return None
        try:
            self._valid_books(p, books, now, check_sell_scope=False)
            cash, qty = self._capacities(p, sides)
            if p.get('terminal') and sides[second] == 'SELL':
                _require_sell_scope(p, second, books[second])
        except ValueError as exc:
            if first_order is not None:
                return self._cancel(state, p, first_order, now)
            _wait(p, str(exc), 'WAIT_HEDGE')
            return None
        if residual == 0:
            if first_order is not None:
                remaining = d(first_order['quantity']) - d(first_order['filled_qty'])
                if first_order['cancel_attempts'] or not self._maker_still_safe(
                        p, books, sides, first_order, remaining, cash, qty, now):
                    return self._cancel(state, p, first_order, now)
            return None
        basis = d(group['unpaired_value']) / residual
        limits = {leg: max(ZERO, _group_cap(p, leg) - d(group['value'][leg])) for leg in LEGS}
        total = _group_notional_remaining(p)
        if total is not None:
            limits = {leg: min(limit, total) for leg, limit in limits.items()}
        strict = bool(p.get('terminal'))
        buy_ceiling = group.get('hedge_buy_ceiling_usdt') if sides[second] == 'BUY' else None
        quote = market.hedge(books[second], sides[second], residual, basis, d(rules['floor_bp']),
                             rules['floor_enabled'], _remaining_budget(p), limits[second],
                             cash[second], qty[second], now, max_cap=None if strict else CAP,
                             require_sell_bound=strict, buy_ceiling_usdt=buy_ceiling)
        if quote is not None:
            if first_order is not None and first_order['cancel_attempts'] < 2:
                return self._cancel(state, p, first_order, now)
            return self._submit(state, p, second, sides[second], quote.quote, 'IOC', books[second],
                                'HEDGE', now, hedge=quote, basis=basis)
        if waited or halt_first:
            if first_order is not None:
                return self._cancel(state, p, first_order, now)
            _wait(p, '已冻结首腿，现有配平量等待价格保护或人工处理', 'WAIT_HEDGE')
            return None
        book = books[second]
        minimum_price = book.asks[0][0] if sides[second] == 'BUY' else book.bids[0][0]
        lot_qty = (residual // book.step) * book.step
        dust = lot_qty < max(book.min_qty, book.step) or lot_qty * minimum_price < book.min_notional
        if not dust:
            if first_order is not None:
                return self._cancel(state, p, first_order, now)
            _wait(p, '配平价、资金、深度或剩余补救预算不足', 'WAIT_HEDGE')
            return None
        if first_order is not None:
            remaining = d(first_order['quantity']) - d(first_order['filled_qty'])
            if not self._maker_still_safe(p, books, sides, first_order, remaining, cash, qty, now):
                return self._cancel(state, p, first_order, now)
            _wait(p, '当前组正在积累未达配平最小额的零头', 'WAIT_HEDGE')
            return None
        remaining_qty = d(group['target_qty']) - d(group['first_qty'])
        qty[first] = remaining_qty if qty[first] is None else min(qty[first], remaining_qty)
        cash = {leg: min(cash[leg], limits[leg]) for leg in LEGS}
        # The loosened opposing minimum is for pricing the FIRST only. The
        # hedge order always rechecks the real second-leg filters above.
        dust_books = {**books, second: replace(book, min_qty=book.step, min_notional=ZERO)}
        try:
            if strict:
                if sides[first] == 'SELL':
                    _require_sell_scope(p, first, books[first])
                    if buy_ceiling is None or books[first].sell_execution_bound.record() != group.get(
                            'pair_sell_execution_bound'):
                        _wait(p, '原组缺少有效的完整配平预留，停止新增首腿', 'WAIT_HEDGE')
                        return None
                    reserved = residual * d(buy_ceiling)
                else:
                    reserved = residual * book.sell_execution_bound.price * book.fx
                cash[second] = max(ZERO, cash[second] - reserved)
                if total is not None:
                    total = max(ZERO, total - reserved)
            candidate = market.entry(dust_books, sides, cash, qty, _tranche(p), d(rules['edge_bp']), now,
                                     max_cap=None if strict else CAP, total_cash=total, require_sell_bound=strict,
                                     hedge_floor_bp=rules['floor_bp'] if strict else None,
                                     first_leg=first if strict else None, buy_ceiling_usdt=buy_ceiling)
        except ValueError as exc:
            _wait(p, str(exc), 'WAIT_HEDGE')
            return None
        if candidate is None:
            _wait(p, '配平零头保留于当前组，等待合法新增量或人工处理', 'WAIT_HEDGE')
            return None
        selected = candidate.quotes[first]
        first_book = books[first]
        if candidate.policy == 'MAKER' and candidate.first != first:
            native_price = first_book.bids[0][0] if sides[first] == 'BUY' else first_book.asks[0][0]
            notional = candidate.quantity * native_price
            if (notional < first_book.min_notional or notional * first_book.fx > cash[first] or
                    first_book.max_notional is not None and notional > first_book.max_notional):
                _wait(p, '当前组首腿没有合法的被动零头委托', 'WAIT_HEDGE')
                return None
            price_usdt = native_price * first_book.fx
            selected = market.Quote(candidate.quantity, native_price, native_price, price_usdt, price_usdt)
        return self._submit(state, p, first, sides[first], selected, candidate.policy, first_book, 'FIRST', now)

    @staticmethod
    def _maker_still_safe(p, books, sides, order, qty, cash, qty_caps, now):
        if qty <= 0:
            return False
        opposite = other(order['leg'])
        strict = bool(p.get('terminal'))
        quote_qty = qty + d(p['group']['unpaired_qty']) if strict else qty
        quote = market.quote(books[opposite], sides[opposite], quote_qty)
        if quote is None or (qty_caps[opposite] is not None and quote_qty > qty_caps[opposite]):
            return False
        if strict and sides[opposite] == 'BUY':
            ceiling = p['group'].get('hedge_buy_ceiling_usdt')
            if ceiling is None or quote.limit_usdt > d(ceiling):
                return False
            bound = quote_qty * d(ceiling)
        else:
            bound = (market.notional_bound(books[opposite], sides[opposite], quote, require_sell_bound=True)
                     if strict else qty * quote.limit_usdt)
        capacity = cash[opposite]
        if strict:
            capacity = min(capacity, _group_cap(p, opposite) - d(p['group']['value'][opposite]))
            total = _group_notional_remaining(p)
            if total is not None:
                capacity = min(capacity, total)
        if bound > capacity:
            return False
        first_price = d(order['limit_price']) * d(order['fx'])
        buy, sell = (first_price, quote.average_usdt) if order['side'] == 'BUY' else (quote.average_usdt, first_price)
        return (sell / buy - 1) * 10000 >= d(_policy(p)['edge_bp'])

    def _submit(self, state, p, leg, side, quote, policy, book, role, now, *, hedge=None, basis=None):
        group = p['group']
        limit = _group_cap(p, leg)
        strict = bool(p.get('terminal'))
        if strict and side == 'SELL' and quote.limit > book.sell_execution_bound.price:
            _wait(p, '卖单限价超过已证明的成交范围', 'WAIT_HEDGE')
            return None
        ceiling = group.get('hedge_buy_ceiling_usdt')
        if strict and role == 'HEDGE' and side == 'BUY' and ceiling is not None and quote.limit_usdt > d(ceiling):
            _wait(p, '配平买单限价超过本组已预留的 F 上界', 'WAIT_HEDGE')
            return None
        bound = (market.notional_bound(book, side, quote, require_sell_bound=True) if strict
                 else quote.quantity * quote.limit_usdt)
        if d(group['value'][leg]) + bound > limit:
            _wait(p, '本组单腿额度不足', 'WAIT_HEDGE')
            return None
        total = _group_notional_remaining(p)
        if total is not None and bound > total:
            _wait(p, '本组两腿剩余授权额度不足', 'WAIT_HEDGE')
            return None
        pair_bound = group.get('pair_sell_execution_bound')
        if strict and role == 'FIRST' and pair_bound is None:
            _wait(p, '原组缺少双腿执行上界，等待对账或配平', 'WAIT_HEDGE')
            return None
        order_id = uuid4().hex
        reserve = hedge.reservation_usdt if hedge else ZERO
        budget = p['budgets'][p['phase']]
        if reserve > _remaining_budget(p):
            raise PlanError('补救预留超额')
        budget['reserved'] = str(d(budget['reserved']) + reserve)
        order = dict(action='PLACE', id=order_id, plan_id=p['id'], group=group['id'], phase=p['phase'], leg=leg, role=role,
            side=side, policy=policy, quantity=str(quote.quantity), limit_price=str(quote.limit), fx=str(book.fx),
            reduce_only=p['phase'] == 'CLOSE' and p['legs'][leg]['product'] == 'PERP', state='PENDING',
            venue_order_id=None, filled_qty='0', cancel_attempts=0, reservation_usdt=str(reserve),
            reference_usdt=None if hedge is None else str(hedge.reference_usdt),
            basis_usdt=None if basis is None else str(basis), worst_charge_usdt=str(
                max(ZERO, direction(side) * (quote.limit_usdt - hedge.reference_usdt)) if hedge else ZERO))
        if strict:
            close = _active_close(p) if p['phase'] == 'CLOSE' else None
            order['terminal_plan_id'] = close['id'] if close else p['id']
            order['bound_price_usdt'] = str(bound / quote.quantity)
            if side == 'SELL':
                order['sell_execution_bound'] = book.sell_execution_bound.record()
            if role == 'FIRST':
                order['pair_sell_execution_bound'] = pair_bound
        p['orders'][order_id] = order
        group['orders'].append(order_id)
        self._invalidate(p, now)
        _wait(p, '等待原生执行回报', 'WAIT_HEDGE' if role == 'HEDGE' else 'OPENING' if p['phase'] == 'OPEN' else 'CLOSING')
        _record(state, now, 'SUBMIT_INTENT', f'{leg} 腿记录 {policy} 限价委托意图', plan=p['id'], order=order_id)
        return dict(order)
