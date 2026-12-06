"""Offline gateway. Intent, policy, accounting, and authoritative receipt boundaries."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

from experiments.two_leg.store import Store

from . import directional, inventory, ledger, managed_inventory, registry
from .contracts import PACKAGE_FIELDS, digest_of, fields, identifier, load_json, text, validate_intent, validate_signal
from .ledger import D, Rejected, ZERO, event, scope
from .paired import PairedReplay, align_legacy_order_states, mirror, valuation
from .sdk import read_document

FIXTURE_NAMES = ('directional-target', 'two-leg-v1', 'openai-inventory')
SCENARIOS = {'normal', 'stale', 'thin', 'disconnect', 'unknown', 'partial', 'mismatch', 'incomparable', 'reverse', 'converging'}
FINISHED = {'COMPLETE', 'REJECTED', 'PENDING_UNSUPPORTED', 'SUPERSEDED', 'EXPIRED'}


def planner_kind(strategy):
    model = strategy['execution_model']
    if model == 'paired_legs':
        return 'INVENTORY' if strategy['exposure_class'] == 'inventory_spread' else 'PAIRED'
    return {'target_position': 'TARGET', 'multi_leg': 'MULTI_LEG'}[model]


class PairedUncertainty(Rejected):
    """A paired action may have committed before the common view updated."""


class RequestConflict(Rejected):
    """A caller retried a committed request with a different payload."""


def _record_request(apply, actor, request_id, data):
    if request_id is None:
        return apply
    key = identifier(request_id, 'request_id')
    subject = text(actor, '操作身份', maximum=128)
    checksum = digest_of(data)

    def once(state):
        receipts = state.setdefault('workspace_requests', {}).setdefault(subject, {})
        if key in receipts:
            receipt = receipts[key]
            if receipt['digest'] != checksum:
                raise RequestConflict('相同请求编号已用于其他内容，请重新发起。')
            return deepcopy(receipt['result'])
        result = apply(state)
        receipts[key] = dict(digest=checksum, result=deepcopy(result))
        return result
    return once


def _empty():
    return dict(**registry.initial_state(), accounts=ledger.initial_accounts(), positions={}, orders={}, fills={},
                ledger={}, events=[], reservations={}, intents={}, keys={}, groups={}, signals={}, active_instance=None,
                recovery_required=False, recovery_reason=None, market_scenario='normal', market_revision=0,
                snapshot_seed=uuid4().hex,
                reconciled_at=None)


def _snapshot(state, observed_at):
    raw = f"{state['snapshot_seed']}:{state['market_revision']}:{state['active_instance']}:{round(observed_at * 1000000)}"
    return 'fixture-' + sha256(raw.encode()).hexdigest()[:32]


def _freeze(state, now, reason, instance=None):
    if state['recovery_required'] and state['recovery_reason']==reason:
        return
    state.update(recovery_required=True, recovery_reason=reason)
    event(state, now, 'FREEZE', reason, instance=instance)


def _new_group(state, instance, intent, now):
    gid = 'g-' + uuid4().hex
    group = dict(id=gid, instance_id=instance['id'], intent_id=intent['id'], version=instance['version'],
                 config=deepcopy(instance['params']), budget_usdt=instance['budget_usdt'], kind=intent['kind'],
                 status='WAITING', started_at=now, order_ids=[], first_qty='0', first_notional='0',
                 hedged_qty='0', hedge_notional='0', reason=None)
    state['groups'][gid] = group
    intent['group_id'] = gid
    return group


class Platform:
    def __init__(self, directory, *, clock=time, recover_on_open=True):
        self.directory = Path(directory)
        self.clock = clock
        self.store = Store(self.directory / 'platform.sqlite3', application_id=0x53504C54, initial=_empty())
        self.tape = Store(self.directory / 'receipt-tape.sqlite3', application_id=0x53505243,
                          initial={'receipts': {}, 'fenced': []})
        self.store.change(lambda state: self._boot(state, recover=recover_on_open))

    def _boot(self, state, *, recover=True):
        replay_digests = set()
        for name in FIXTURE_NAMES:
            package = read_document(Path(__file__).with_name('examples') / (name + '.json'))
            verified = registry.register(state, package)
            if name in ('two-leg-v1', 'openai-inventory'):
                replay_digests.add(verified['digest'])
        self._auto_signal_digests = frozenset(replay_digests)
        if not recover:
            return
        state['market_revision'] += 1
        if state['active_instance'] is not None or state['reservations']:
            instance = state['instances'].get(state['active_instance'])
            _freeze(state, self.clock(), '离线进程重新启动，先查询原订单和账户快照', instance)

    def replays_signals(self, instance):
        return instance['definition_digest'] in self._auto_signal_digests

    @staticmethod
    def bound_pair(state, instance):
        intent = state['intents'].get(instance.get('current_intent'))
        if (not intent or intent['kind'] != 'PAIRED' or intent['instance_id'] != instance['id']
                or intent['definition_digest'] != instance['definition_digest'] or planner_kind(instance) != 'PAIRED'
                or instance['market_ids'] != [scope(market) for market in ledger.PAIRED]):
            return None
        group = state['groups'].get(intent.get('group_id'))
        if (group and group['instance_id'] == instance['id'] and group['intent_id'] == intent['id']
                and group.get('plan_id') and group.get('source') == 'TWO_LEG_OFFLINE_REPLAY'):
            return group
        return None

    @staticmethod
    def _instance(state, key):
        if type(key) is not str or key not in state['instances']:
            raise Rejected('策略实例不存在')
        return state['instances'][key]

    @staticmethod
    def _definition(state, instance):
        definition = state['definitions'][f"{instance['strategy_id']}@{instance['version']}"]
        if (definition['digest'] != instance['definition_digest'] or definition['digest'] !=
                digest_of({key: definition[key] for key in PACKAGE_FIELDS})):
            raise Rejected('实例绑定的固定版本发生漂移')
        return definition

    @staticmethod
    def _bind(state, instance, definition):
        instance['market_ids'] = [scope(row) for row in definition['manifest']['markets']]
        instance['max_order_usdt'] = definition['risk']['max_order_usdt']
        instance['leverage'] = definition['risk']['leverage']
        instance['run_mode'] = definition['manifest']['run_mode']
        instance['execution_model'] = definition['manifest']['execution_model']
        instance['exposure_class'] = definition['manifest']['exposure_class']
        managed_inventory.bind(instance, definition)

    @staticmethod
    def _require_ready(state, instance, *, risk=True):
        if state['active_instance'] != instance['id']:
            raise Rejected('未获得唯一离线执行席位')
        if state['recovery_required']:
            raise Rejected('对账门禁仍冻结，需先查询原订单与账户')
        if risk and instance['status'] != 'RUNNING':
            raise Rejected('策略已暂停或停止新增风险')

    @staticmethod
    def _current(state, instance):
        return state['intents'].get(instance.get('current_intent'))

    @staticmethod
    def _outstanding(state, instance):
        return any(row['instance_id'] == instance['id'] and row['status'] in ('PENDING', 'WORKING', 'CANCEL_PENDING')
                   for row in state['orders'].values())

    def _scope_action(self, state, instance, action, now, *, actor='offline_operator'):
        if action == 'START':
            if state['active_instance'] not in (None, instance['id']):
                raise Rejected('已有未结束的计划或归属敞口，仅允许一个活跃席位')
            if state['recovery_required']:
                raise Rejected('需要先恢复核对')
            if instance.get('unwind_requested'):
                raise Rejected('先完成已确认的库存处置')
            if any(key not in state['accounts'] for key in instance['market_ids']):
                raise Rejected('账户未纳入离线执行夹具')
            model = instance['execution_model']
            manifest = self._definition(state, instance)['manifest']
            if manifest['allowed_intents'] != [planner_kind(instance)]:
                raise Rejected('本机执行器无法覆盖策略声明的全部意图。')
            expected = ((ledger.DIRECTIONAL,) if model == 'target_position' else
                        ledger.INVENTORY if instance['exposure_class'] == 'inventory_spread' else ledger.PAIRED)
            if model != 'multi_leg' and instance['market_ids'] != [scope(market) for market in expected]:
                raise Rejected('该离线计划器没有此市场组合的已验收模拟适配')
            for account_id in instance['market_ids']:
                ledger.reconcile_account(state, state['accounts'][account_id])
            rule = managed_inventory.state_for(instance)
            if rule:
                if rule['completed'] >= rule['limit']:
                    raise Rejected('该实例已达到固定版本的成交轮数上限。')
                managed_inventory.start(rule, now)
            state['active_instance'] = instance['id']
            state['market_revision'] += 1
            instance.update(status='RUNNING', reason=None, heartbeat_at=now)
            state['reconciled_at'] = now
        else:
            if state['active_instance'] != instance['id']:
                raise Rejected('该实例没有活动执行席位')
            if action == 'STOP' and (state['recovery_required'] or self._outstanding(state, instance)):
                raise Rejected('请先核对在途订单后再停止')
            instance.update(status='PAUSED' if action == 'PAUSE' else 'STOPPED',
                            reason='保留已确认仓位，不再生成新风险', heartbeat_at=now)
            rule = managed_inventory.state_for(instance)
            if rule:
                managed_inventory.stop(rule, instance['status'])
            prior = self._current(state, instance)
            if action == 'STOP' and prior and prior['kind'] == 'TARGET' and prior['status'] not in FINISHED:
                prior['status'] = 'SUPERSEDED'
                if prior.get('group_id'):
                    state['groups'][prior['group_id']]['status'] = 'SUPERSEDED'
            if action == 'STOP' and prior and prior['kind'] == 'PAIRED' and ledger.exposure(state, instance) == 0:
                group = state['groups'].get(prior.get('group_id'))
                if group is not None:
                    group['status'] = 'STOPPED_FLAT'
                    for account_id in instance['market_ids']:
                        state['reservations'].pop(f"pair:{group['id']}:{account_id}", None)
            if action == 'STOP' and ledger.exposure(state, instance) == 0 and not any(
                    row['instance_id'] == instance['id'] for row in state['reservations'].values()):
                state['active_instance'] = None
                if prior and prior['status'] not in FINISHED:
                    prior['status'] = 'SUPERSEDED'
        event(state, now, action, '已确认离线操作', instance=instance, actor=actor)

    def _record_proposal(self, state, raw, signal, now, *, risk=True):
        if type(raw) is not dict or type(signal) is not dict:
            raise Rejected('信号和交易意图必须为 JSON 对象')
        instance = self._instance(state, raw.get('instance_id'))
        definition = self._definition(state, instance)
        key = raw.get('id')
        known = state['intents'].get(key) if isinstance(key, str) else None
        input_digest = digest_of(dict(intent=raw, signal=signal))
        if known is not None:
            if known['input_digest'] != input_digest:
                raise Rejected('同一意图 ID 的提案内容冲突')
            return known
        self._require_ready(state, instance, risk=risk)
        proposal = validate_intent(raw, instance, definition, now=now)
        admitted_kind = planner_kind(instance)
        if definition['manifest']['allowed_intents'] != [admitted_kind]:
            raise Rejected('本机执行器无法覆盖策略声明的全部意图。')
        if proposal['kind'] != admitted_kind:
            raise Rejected('意图类型与离线计划器绑定不匹配')
        signal = validate_signal(signal, now=now, max_age=definition['risk']['max_data_age_seconds'])
        if any(signal[name] != proposal[alias] for name, alias in
               (('id', 'signal_id'), ('instance_id', 'instance_id'), ('strategy_version', 'strategy_version'),
                ('snapshot_id', 'snapshot_id'), ('observed_at', 'observed_at'), ('expires_at', 'expires_at'))):
            raise Rejected('信号与交易意图的实例、时间或数据快照不匹配')
        if signal['snapshot_id'] != _snapshot(state, signal['observed_at']):
            raise Rejected('数据快照不匹配或已替换')
        if state['market_scenario'] in ('stale', 'disconnect', 'mismatch', 'incomparable'):
            raise Rejected('当前行情、账户或可比性不可用')
        if proposal['kind'] == 'INVENTORY':
            target = proposal['target']
            if (D(target['max_qty']) > D(instance['params'].get('max_qty', '1'))
                    or D(target['min_net_bp']) < D(instance['params'].get('min_net_bp', '25'))):
                raise Rejected('意图不得放宽已固定的库存规模或价差约束')
        if proposal['kind'] == 'PAIRED':
            plan, params = proposal['target']['plan'], instance['params']
            if (D(plan['target_usdt']) > D(params.get('target_usdt', '50'))
                    or D(plan['tranche_usdt']) > D(params.get('tranche_usdt', '200'))
                    or D(plan['opening']['edge_bp']) < D(params.get('edge_bp', '100'))
                    or D(plan['opening']['floor_bp']) < D(params.get('floor_bp', '50'))
                    or plan['opening']['floor_enabled'] is not True):
                raise Rejected('双腿提案不得放宽实例已批准的金额、价差或配平门槛')
        idem = f"{instance['id']}:{proposal['idempotency_key']}"
        if idem in state['keys']:
            raise Rejected('幂等键已绑定另一意图')
        previous = self._current(state, instance)
        if previous and previous['status'] not in FINISHED:
            raise Rejected('上一轮交易尚未安全结算')
        historical_signal = state['signals'].get(signal['id'])
        if historical_signal is not None:
            raise Rejected('该信号已用于其他意图')
        proposal.update(input_digest=input_digest, status='WAITING', group_id=None,
                        config=deepcopy(instance['params']), budget_usdt=instance['budget_usdt'],
                        definition_digest=instance['definition_digest'])
        if proposal['kind'] == 'MULTI_LEG':
            proposal.update(status='PENDING_UNSUPPORTED', reason='通用多腿已校验，三腿及以上执行尚需专用验收')
        state['signals'][signal['id']] = signal
        state['keys'][idem] = proposal['id']
        state['intents'][proposal['id']] = proposal
        instance['current_intent'] = proposal['id']
        event(state, now, 'SIGNAL', '验证策略信号及快照', instance=instance, signal_id=signal['id'])
        event(state, now, 'RISK', proposal.get('reason', '通过意图校验，执行前仍需资金与盘口检查'),
              instance=instance, intent_id=proposal['id'])
        return proposal

    def _proposal(self, state, instance, kind, target, now, *, risk=True, source='offline-fixture'):
        identity = uuid4().hex
        common = dict(instance_id=instance['id'], strategy_version=instance['version'],
                      snapshot_id=_snapshot(state, now), observed_at=now, expires_at=now + 180)
        signal = dict(**common, id='sig-' + identity, source=source)
        raw = dict(**common, id='intent-' + identity, idempotency_key=identity, signal_id=signal['id'],
                   kind=kind, target=target)
        return self._record_proposal(state, raw, signal, now, risk=risk)

    def _direction_target(self, state, instance, *, qty, unit, reason, allow_reverse, now):
        account = state['accounts'][instance['market_ids'][0]]
        current = D(account['net_qty'])
        number = D(qty)
        book = inventory.fixture_book(ledger.DIRECTIONAL, now, state['market_scenario'])
        units = (number if unit == 'base' else number / book.asks[0][0] if unit == 'notional'
                 else number * D(instance['budget_usdt']) / book.asks[0][0])
        side_buy = units > current
        limit = book.asks[-1][0] if side_buy or current < 0 and not number else book.bids[-1][0]
        target = dict(qty=str(number), unit=unit, limit_price=str(limit), reason=reason.lower(),
                      allow_reverse=allow_reverse)
        return self._proposal(state, instance, 'TARGET', target, now, risk=not (number == 0 and reason != 'SIGNAL'),
                              source='offline-operator-target')

    def _default_pair(self, instance):
        params = instance['params']
        return dict(plan=dict(name=instance['name'], kind='FUNDING',
                    target_usdt=params.get('target_usdt', '50'),
                    tranche_usdt=str(min(D(params.get('tranche_usdt', '200')), D(instance['max_order_usdt']))),
                    opening=dict(edge_bp=params.get('edge_bp', '100'), floor_bp=params.get('floor_bp', '50')),
                    legs={leg: {**{key: market[key] for key in ('venue', 'account', 'product')},
                                'symbol': market['instrument'], 'side': side}
                          for leg, side, market in zip(('A', 'B'), ('BUY', 'SELL'), ledger.PAIRED, strict=True)}))

    def _pair(self, state, instance, intent, now, action='STEP', closing=None):
        group = state['groups'][intent['group_id']]
        manifest = self._definition(state, instance)['manifest']
        exit_only = manifest['allowed_intents'] != ['PAIRED']
        if (exit_only and not self.bound_pair(state, instance)
                and not (action == 'RECONCILE' and intent['instance_id'] == group['instance_id'] == instance['id']
                         and intent['id'] == group['intent_id'] and intent['definition_digest'] == instance['definition_digest'])):
            raise Rejected('这个版本只允许处理已有的双腿执行组。')
        budget = D(instance['budget_usdt'])
        for account_id in instance['market_ids']:
            ledger.reconcile_account(state, state['accounts'][account_id])
        if budget / 2 > min(D(state['accounts'][key]['initial_quote']) * D(instance['leverage'])
                            for key in instance['market_ids']):
            raise Rejected('双腿预算超过各自预存资金')
        # Ownership of this path is committed before the frozen engine mutates.
        # New intents never reuse a completed plan's native database.
        path = self.directory / 'paired' / instance['id'] / group['id']
        simulation = PairedReplay(path, self.clock, budget)
        native_state = simulation.engine.read()
        plan = native_state['plan']
        if plan is None:
            if group.get('plan_id'):
                raise Rejected('原双腿账本缺失')
            if action == 'RECONCILE':
                return
            if action != 'STEP':
                raise Rejected('未建立双腿计划')
            identity = simulation.engine.save_draft(intent['target']['plan'])
            simulation.engine.action(identity, 'CONFIRM', confirm=True)
            plan = simulation.engine.read()['plan']
        if group.get('plan_id') not in (None, plan['id']):
            raise Rejected('恢复账本不属于当前双腿计划')
        if plan['status'] != 'COMPLETE':
            if action == 'CLOSE':
                simulation.engine.action(plan['id'], 'CLOSE', confirm=True, closing=closing)
            elif action == 'END_OPEN':
                simulation.engine.action(plan['id'], 'END_OPEN', confirm=True)
            elif action == 'PAIR_BUDGET':
                if plan['phase'] != closing['phase']:
                    raise Rejected('补救预算只允许更改当前阶段')
                simulation.engine.action(plan['id'], 'BUDGET', confirm=True, budget_usdt=closing['rescue_usdt'])
            elif action == 'RECONCILE':
                simulation.simulate('restore')
                if simulation.engine.read()['plan']['needs_sync']:
                    raise Rejected('双腿账户或订单仍未核对')
            else:
                scenario = state['market_scenario']
                if (exit_only or now >= intent['expires_at']) and plan['phase'] == 'OPEN' and not plan['end_open']:
                    simulation.engine.action(plan['id'], 'END_OPEN', confirm=True)
                    plan['end_open'] = True
                if instance['status'] == 'RUNNING' and plan['paused'] and not plan['end_open']:
                    simulation.engine.action(plan['id'], 'RESUME', confirm=True)
                elif instance['status'] != 'RUNNING' and plan['closing'] is None and not plan['end_open'] and not plan['paused']:
                    simulation.engine.action(plan['id'], 'PAUSE', confirm=True)
                if scenario in ('stale', 'thin'):
                    simulation.simulate(scenario)
                elif scenario == 'normal':
                    simulation.venue.set_conditions(market='normal')
                simulation.simulate({'unknown': 'unknown_submit', 'partial': 'first_partial'}.get(scenario, 'advance'))
                if scenario == 'unknown':
                    _freeze(state, now, '双腿原订单回报未知，须先对账', instance)
        native_state = simulation.engine.read()
        plan = native_state['plan']
        mirror(state, instance, group, plan, audit=native_state['events'], now=now)
        instance['paired'].update(valuation(state, instance, plan, simulation.venue.data, now))
        instance.update(reason=plan['reason'], heartbeat_at=now)
        if plan['status'] == 'COMPLETE':
            intent['status'] = 'COMPLETE'
            if exit_only or instance['run_mode'] == 'one_shot' or instance['status'] != 'RUNNING':
                instance['status'] = 'STOPPED'
                state['active_instance'] = None
            for account_id in instance['market_ids']:
                state['reservations'].pop(f"pair:{group['id']}:{account_id}", None)
        elif not state['recovery_required']:
            intent['status'] = 'RUNNING'
            if not plan['needs_sync']:
                state['reconciled_at'] = now

    def _finish_inventory(self, state, instance, intent, group, now):
        state['reservations'].pop('hedge:' + group['id'], None)
        group.update(status='COMPLETE', finished_at=now)
        intent['status'] = 'COMPLETE'
        unwind = intent.get('unwind') is True
        if D(group['first_qty']):
            group['spread_capture_usdt'] = str(D(group['first_notional']) - D(group['hedge_notional']))
            rows = [row for row in state['ledger'].values() if row['group_id'] == group['id']]
            fees = [row for row in rows if row['type'] == 'FEE']
            if fees and all(row['currency'] == 'USDT' and row['amount'] is not None for row in fees):
                paid = sum((D(row['amount']) for row in fees), ZERO)
                realized = sum((D(row['amount']) for row in rows if row['type'] == 'REALIZED_PNL'), ZERO)
                group.update(fees_usdt=str(paid), realized_pnl_usdt=str(realized),
                             net_spread_capture_usdt=str(D(group['spread_capture_usdt']) - paid))
            counter = 'unwind_rounds' if unwind else 'rounds'
            instance[counter] = instance.get(counter, 0) + 1
        if intent.get('managed_inventory'):
            filled = D(group['first_qty']) > 0
            managed_inventory.finish_attempt(state, instance, now, filled=filled,
                                             reason=None if filled else '原委托核对后无成交，本轮未计数。')
        if unwind and ledger.exposure(state, instance) == 0:
            instance.update(status='STOPPED', unwind_requested=False, reason=None)
            state['active_instance'] = None
        event(state, now, 'GROUP_COMPLETE', '本轮库存成交与账户完成核对', instance=instance, group=group['id'])

    def _prepare(self, state, key):
        now = self.clock()
        instance = self._instance(state, key)
        self._require_ready(state, instance, risk=False)
        intent = self._current(state, instance)
        model = instance['execution_model']
        rule = managed_inventory.state_for(instance)
        if ((intent is None or intent['status'] in FINISHED) and not instance.get('unwind_requested')
                and not rule and not self.replays_signals(instance)):
            return None
        if state['market_scenario'] == 'incomparable' and instance['exposure_class'] != 'inventory_spread':
            raise Rejected('当前行情计价口径不匹配')
        if model == 'paired_legs' and instance['exposure_class'] != 'inventory_spread':
            if intent is None or intent['status'] in FINISHED:
                intent = self._proposal(state, instance, 'PAIRED', self._default_pair(instance), now)
            if intent.get('group_id') is None:
                group = _new_group(state, instance, intent, now)
                amount = D(instance['budget_usdt']) / 2
                for account_id in instance['market_ids']:
                    cash, _ = ledger.available(state, account_id)
                    if cash < amount:
                        raise Rejected('两腿需要分别预留模拟账户额度')
                    state['reservations'][f"pair:{group['id']}:{account_id}"] = dict(
                        instance_id=key, account_id=account_id, group_id=group['id'],
                        quote=str(amount), base='0', risk=str(amount))
            return ('PAIRED', intent['id'])
        if self._outstanding(state, instance):
            raise Rejected('在途订单需先按原订单号核对')
        if intent is None or intent['status'] in FINISHED:
            unwind = instance.get('unwind_requested') is True
            if instance['exposure_class'] != 'inventory_spread' or (instance['status'] != 'RUNNING' and not unwind):
                return None
            target = dict(max_qty=instance['params'].get('max_qty', '1'),
                          min_net_bp=instance['params'].get('min_net_bp', '25'))
            if rule and not unwind:
                if not managed_inventory.check(state, instance, target, now):
                    return None
            elif state['market_scenario'] in ('stale', 'incomparable', 'disconnect', 'mismatch'):
                instance['reason'] = '行情失效或两个市场的配比未经核对'
                event(state, now, 'WAIT', instance['reason'], instance=instance)
                return None
            source = 'offline-operator-unwind' if unwind else 'managed-inventory' if rule else 'offline-fixture'
            intent = self._proposal(state, instance, 'INVENTORY', target, now, risk=not unwind, source=source)
            if unwind:
                intent['unwind'] = True
            elif rule:
                intent['managed_inventory'] = True
        group = state['groups'].get(intent.get('group_id'))
        if now >= intent['expires_at'] and (group is None or not D(group['first_qty']) - D(group['hedged_qty'])):
            intent['status'] = 'EXPIRED'
            if group is not None:
                group['status'] = 'EXPIRED'
            if intent.get('managed_inventory'):
                managed_inventory.finish_attempt(state, instance, now, filled=False, reason='意图已过期，本轮未计数。')
            event(state, now, 'EXPIRE', '意图到期，保持已确认仓位', instance=instance)
            return None
        if intent['kind'] == 'TARGET':
            account_id = instance['market_ids'][0]
            account = state['accounts'][account_id]
            book = inventory.fixture_book(account, now, state['market_scenario'])
            target = {**intent['target'], 'reason': intent['target']['reason'].upper()}
            risk_budget = min(D(instance['budget_usdt']), D(account['quote']) * D(instance['leverage']))
            result = directional.plan(target, book, current_qty=account['net_qty'], budget_usdt=risk_budget,
                                      max_order_usdt=instance['max_order_usdt'],
                                      allow_reverse=instance['params'].get('allow_reverse') is True, now=now)
            instance.update(target_qty=result['target_qty'], reason=result['reason'], heartbeat_at=now)
            if result['complete']:
                intent['status'] = 'COMPLETE'
                if group:
                    group['status'] = 'COMPLETE'
                if instance['status'] == 'STOPPED' and ledger.exposure(state, instance) == 0:
                    state['active_instance'] = None
                return None
            command, reducing = result['command'], result['reducing']
            if command is None or (instance['status'] != 'RUNNING' and not reducing):
                event(state, now, 'WAIT', result['reason'], instance=instance)
                return None
            if command['side'] == 'SELL':
                command['notional_guard_price'] = str(book.bids[0][0])
            pending_hedge = None
        else:
            unwind = intent.get('unwind') is True
            if group is None and instance['status'] != 'RUNNING' and not unwind:
                return None
            shadow = state['reservations'].pop('hedge:' + group['id'], None) if group else None
            previous_reason = instance.get('reason')
            decision, reason, spread = inventory.plan(state, instance, intent['target'], now, group=group, unwind=unwind)
            heartbeat = instance.get('heartbeat_at')
            if (decision is not None or reason != previous_reason or spread != instance.get('spread_bp')
                    or heartbeat is None or not 0 <= now-heartbeat < 15):
                # Continue checking each book. Unchanged waits only need a periodic durable heartbeat.
                instance.update(reason=reason, spread_bp=spread, heartbeat_at=now)
            if decision is None:
                if shadow:
                    state['reservations']['hedge:' + group['id']] = shadow
                if reason is not None and reason != previous_reason:
                    event(state, now, 'WAIT', reason, instance=instance, group=group['id'] if group else None)
                return None
            account_id, command, book, pending_hedge = decision
            reducing = unwind
        group = group or _new_group(state, instance, intent, now)
        if intent.get('unwind') is True:
            group['purpose'] = 'INVENTORY_UNWIND'
        if pending_hedge:
            state['reservations']['hedge:' + group['id']] = dict(pending_hedge, instance_id=key, group_id=group['id'])
        command['id'] = sha256(f"{group['id']}:{len(group['order_ids'])}".encode()).hexdigest()[:32]
        cash, base = ledger.available(state, account_id)
        ledger.reserve(state, instance, account_id, command, group=group['id'], reducing=reducing)
        state['orders'][command['id']]['market_revision'] = state['market_revision']
        group.update(status='DISPATCH_PENDING', reason=None)
        group['order_ids'].append(command['id'])
        intent['status'] = 'RUNNING'
        account = state['accounts'][account_id]
        derivative = account['product'] == 'PERP'
        if derivative:
            base = D(account['net_qty'])
        event(state, now, 'RESERVE', '通过账户、策略预算和限价检查，预留后交付原生执行',
              instance=instance, group=group['id'], order=command['id'])
        return command, book, cash, base, derivative, state['market_scenario']

    def _dispatch(self, command, book, cash, base, derivative, scenario):
        from .native import execute, verify_receipt

        def write(tape):
            oid = command['id']
            if oid in tape['fenced'] or oid in tape['receipts']:
                raise Rejected('原委托已核销或已有终态，拒绝再次执行')
            # The local native engine has no external effects. A crash during
            # this transaction leaves no published receipt and recovery fences it.
            native_command = {key: command[key] for key in ('id', 'side', 'quantity', 'limit_price', 'policy', 'reduce_only')}
            receipt = execute(native_command, book, cash_usdt=cash, base_units=base, leverage=derivative,
                              fault='partial' if scenario == 'partial' else None)
            verify_receipt(receipt, command=native_command)
            tape['receipts'][oid] = receipt
            return receipt

        def guarded(state):
            order = state['orders'].get(command['id'])
            if order is None or order['status'] != 'PENDING' or command['id'] not in state['reservations']:
                raise Rejected('委托已核销或缺少有效预留')
            if any(order.get(key) != value for key, value in command.items()):
                raise Rejected('拟派发委托与已批准意图不同')
            instance = self._instance(state, order['instance_id'])
            self._require_ready(state, instance, risk=False)
            now = self.clock()
            group = state['groups'][order['group_id']]
            protective = order['reducing'] or (group['kind'] == 'INVENTORY' and order['side'] == 'BUY')
            if (order['market_revision'] != state['market_revision'] or scenario != state['market_scenario']
                    or (not protective and (instance['status'] != 'RUNNING'
                        or now >= state['intents'][group['intent_id']]['expires_at']))):
                raise Rejected('最终派发前授权、行情或风险状态已变化')
            book.validate(now)
            ledger.reconcile_account(state, state['accounts'][order['account_id']])
            return self.tape.change(write)

        return self.store.change(guarded)

    def _apply_receipt(self, state, order_id, receipt, now):
        order = state['orders'][order_id]
        prior = order.get('receipt')
        filled = ledger.settle(state, order_id, receipt, now)
        if prior is not None:
            return
        instance = state['instances'][order['instance_id']]
        group = state['groups'][order['group_id']]
        intent = state['intents'][group['intent_id']]
        account = state['accounts'][order['account_id']]
        native_qty = receipt.get('position_qty')
        projected = account['net_qty'] if account['product'] == 'PERP' else account['inventory']
        if receipt['status'] != 'ABSENT' and (native_qty is None or D(native_qty) != D(projected)):
            raise Rejected('原生账户数量与按成交归集的数量不一致')
        group['status'] = 'WAITING'
        event(state, now, 'TERMINAL', receipt['status'], instance=instance, group=group['id'], order=order_id)
        if group['kind'] == 'INVENTORY':
            value = sum((D(f['qty']) * D(f['price']) for f in receipt['fills']), ZERO)
            shadow_key = 'hedge:' + group['id']
            if order['side'] == 'SELL':
                group.update(first_qty=str(filled), first_notional=str(value))
                shadow = state['reservations'].get(shadow_key)
                if shadow and filled:
                    fraction = filled / D(order['quantity'])
                    for field in ('quote', 'risk'):
                        shadow[field] = str(D(shadow[field]) * fraction)
                if not filled:
                    self._finish_inventory(state, instance, intent, group, now)
            else:
                group.update(hedged_qty=str(D(group['hedged_qty']) + filled),
                             hedge_notional=str(D(group['hedge_notional']) + value))
                if D(group['hedged_qty']) == D(group['first_qty']):
                    self._finish_inventory(state, instance, intent, group, now)
                else:
                    residual = D(group['first_qty']) - D(group['hedged_qty'])
                    risk = residual * D(order['limit_price'])
                    state['reservations'][shadow_key] = dict(
                        instance_id=instance['id'], account_id=order['account_id'], group_id=group['id'],
                        quote=str(risk * D('1.001')), base='0', risk=str(risk))
        elif instance.get('target_qty') is not None and D(state['accounts'][order['account_id']]['net_qty']) == D(instance['target_qty']):
            group.update(status='COMPLETE', finished_at=now)
            intent['status'] = 'COMPLETE'
            if instance['status'] == 'STOPPED' and ledger.exposure(state, instance) == 0:
                state['active_instance'] = None
        state['reconciled_at'] = now

    def step(self, key):
        prepared = self.store.change(lambda state: self._prepare(state, key))
        if prepared is None:
            return
        if prepared[0] == 'PAIRED':
            def advance(state):
                instance = self._instance(state, key)
                self._require_ready(state, instance, risk=False)
                intent = self._current(state, instance)
                if intent is None or intent['id'] != prepared[1] or intent['status'] in FINISHED:
                    raise Rejected('双腿意图已变更或结束')
                self._pair(state, instance, intent, self.clock())
            try:
                self.store.change(advance)
            except Exception as exc:
                def pause_pair(state):
                    if state['active_instance'] == key:
                        _freeze(state, self.clock(), '双腿处理后需要重新核对：' + str(exc), self._instance(state, key))
                self.store.change(pause_pair)
            return
        command, *_rest, scenario = prepared
        try:
            receipt = self._dispatch(*prepared)
            if scenario == 'unknown':
                raise Rejected('注入：原生已处理，回报在本地交付前丢失')
            self.store.change(lambda state: self._apply_receipt(state, command['id'], receipt, self.clock()))
        except Exception as exc:
            def freeze(state):
                _freeze(state, self.clock(), str(exc), self._instance(state, key))
            self.store.change(freeze)

    def _query(self, tape, order):
        from .native import verify_receipt

        oid = order['id']
        receipt = tape['receipts'].get(oid)
        if receipt is not None:
            verify_receipt(receipt, command=order)
            return receipt
        if oid not in tape['fenced']:
            tape['fenced'].append(oid)
        return dict(order_id=oid, venue_order_id=None, status='ABSENT', fills=[])

    def recover(self, key, *, actor=None, request_id=None):
        def apply(state):
            now = self.clock()
            instance = self._instance(state, key)
            if state['active_instance'] != key:
                raise Rejected('该实例没有活动执行席位')
            if state['market_scenario'] in ('disconnect', 'mismatch'):
                raise Rejected('模拟账户尚未恢复连接或一致性')
            for order in state['orders'].values():
                if order['instance_id'] != key or 'native_group_id' in order:
                    continue
                if order['status'] == 'PENDING':
                    receipt = self.tape.change(lambda tape: self._query(tape, order))
                    self._apply_receipt(state, order['id'], receipt, now)
                elif order['status'] != 'ABSENT':
                    from .native import verify_receipt
                    receipt = self.tape.read()['receipts'].get(order['id'])
                    if receipt is None or receipt != order.get('receipt'):
                        raise Rejected('已确认订单的原生证据缺失或与账本冲突')
                    verify_receipt(receipt, command=order)
            intent = self._current(state, instance)
            if intent and intent['kind'] == 'PAIRED' and intent.get('group_id') and intent['status'] not in FINISHED:
                self._pair(state, instance, intent, now, action='RECONCILE')
            for account_id in instance['market_ids']:
                ledger.reconcile_account(state, state['accounts'][account_id])
            state.update(recovery_required=False, recovery_reason=None, reconciled_at=now)
            event(state, now, 'RECONCILE', '核对原委托、成交、账户仓位和预留', instance=instance, actor=actor or 'gateway')
        try:
            self.store.change(_record_request(apply, actor, request_id, dict(action='RECONCILE',instance_id=key,confirm=True)))
        except RequestConflict:
            raise
        except (ValueError, KeyError, TypeError, ArithmeticError, RuntimeError) as exc:
            self.store.change(lambda state: _freeze(state, self.clock(), str(exc), self._instance(state, key))
                              if state['active_instance'] == key else None)
            raise Rejected(str(exc)) from exc

    def view(self):
        state = self.store.read()
        align_legacy_order_states(state)
        now = self.clock()
        instances, accounts, alerts = [], [], []
        for account_id, account in state['accounts'].items():
            quote, base = ledger.available(state, account_id)
            reserved = sum((D(row['quote']) for row in state['reservations'].values()
                            if row['account_id'] == account_id), ZERO)
            accounts.append(dict(account, available_quote=str(quote), available_base=str(base),
                                 reserved_quote=str(reserved), source='LOCAL_FIXTURE'))
        for instance in state['instances'].values():
            current = self._current(state, instance)
            group = state['groups'].get(current.get('group_id')) if current else None
            metrics = ledger.metrics(state, instance)
            metrics.update(instance.get('paired', {}))
            if state['recovery_required'] or state['market_scenario'] in ('stale', 'disconnect', 'mismatch', 'incomparable'):
                for field in ('exit_coverage', 'exit_gross', 'exit_fee', 'exit_net'):
                    if field in metrics:
                        metrics[field] = None
            metrics.update({name: instance[name] for name in ('target_qty', 'rounds', 'spread_bp') if name in instance})
            related = [account for account in accounts if account['id'] in instance['market_ids']]
            if instance['execution_model'] == 'target_position' and related:
                metrics['actual_qty'] = related[0]['net_qty']
            if instance['exposure_class'] == 'inventory_spread':
                metrics['inventory'] = related
                metrics['rounds'] = instance.get('rounds', 0)
                metrics['unpaired_qty'] = str(D(group['first_qty']) - D(group['hedged_qty'])) if group else '0'
                remainder = inventory.hedge_conditions(state,instance,current,group,self.clock())
                if remainder:
                    metrics['inventoryHedge'] = remainder
                    if remainder['state'] == 'CHECK_ORIGINAL':
                        metrics.update(unpaired_qty=None, exposure_usdt=None)
                metrics['spread_capture_usdt'] = str(sum((D(row.get('spread_capture_usdt', '0'))
                    for row in state['groups'].values() if row['instance_id'] == instance['id']), ZERO))
            active = state['active_instance'] == instance['id']
            if active and state['recovery_required']:
                alerts.append(dict(instance_id=instance['id'], severity='danger', code='RECOVERY_REQUIRED',
                                   message=state['recovery_reason']))
            if active and D(metrics.get('unpaired_qty') or '0'):
                alerts.append(dict(instance_id=instance['id'], severity='warning', code='UNPAIRED',
                                   message='现有两腿未配平，新的执行组已冻结'))
            if active and instance.get('reason') and instance['reason'] not in ('bounded_ioc', 'target_reached'):
                alerts.append(dict(instance_id=instance['id'], severity='warning', code='WAITING',
                                   message=instance['reason']))
            instances.append(dict(instance, metrics=metrics, active=active, markets=related,
                                  intent_status=current['status'] if current else None, bound_pair=bool(self.bound_pair(state, instance))))
        reserved_usdt = sum((D(row['quote']) for row in state['reservations'].values()), ZERO)
        realized = sum((D(row['amount']) for row in state['ledger'].values()
                        if row['type'] == 'REALIZED_PNL' and row['currency'] == 'USDT'), ZERO)
        orders = [{k: v for k, v in row.items() if k != 'receipt'} for row in state['orders'].values()]
        return dict(mode='OFFLINE_REPLAY', live_enabled=False, production_status='NOT READY / LIVE DISABLED',
                    as_of=now, snapshot_id=_snapshot(state, now), observed_at=now, instances=instances,
                    definitions=[dict(value, strategy_id=value['manifest']['strategy_id'],
                                      version=value['manifest']['strategy_version'], name=value['manifest']['title'])
                                 for value in state['definitions'].values()],
                    accounts=accounts, groups=list(state['groups'].values()), orders=orders,
                    fills=list(state['fills'].values()), events=state['events'][-250:],
                    ledger=list(state['ledger'].values()), reservations=list(state['reservations'].values()),
                    alerts=alerts, active_instance=state['active_instance'], recovery_required=state['recovery_required'],
                    recovery_reason=state['recovery_reason'],
                    market_scenario=state['market_scenario'], reconciled_at=state['reconciled_at'],
                    summary=dict(reserved_usdt=str(reserved_usdt), realized_pnl=str(realized)),
                    policy=dict(live_enabled=False, active_limit=1, leverage_max=1, order_limit_usdt='200',
                                transfers_enabled=False, approved_write_connectors=[]))

    def action(self, data, *, actor=None, request_id=None):
        try:
            return self._action(data, actor=actor, request_id=request_id)
        except ValueError as exc:
            key = data.get('instance_id') if type(data) is dict else None
            def rejected(state):
                instance = state['instances'].get(key) if isinstance(key, str) else None
                if isinstance(exc, PairedUncertainty) and instance:
                    _freeze(state, self.clock(), str(exc), instance)
                event(state, self.clock(), 'REJECTED', str(exc), instance=instance)
            self.store.change(rejected)
            raise

    def _action(self, data, *, actor=None, request_id=None):
        if type(data) is not dict:
            raise Rejected('操作须为 JSON 对象')
        action = data.get('action')
        allowed = {
            'CREATE': (('strategy_id', 'version', 'name', 'params', 'budget_usdt'), ()),
            'IMPORT': (('package',), ()),
            'IMPORT_TEXT': (('package_text',), ()),
            'MIGRATE': (('instance_id', 'version', 'confirm'), ('params',)),
            'START': (('instance_id', 'confirm'), ()), 'PAUSE': (('instance_id', 'confirm'), ()),
            'STOP': (('instance_id', 'confirm'), ()), 'STEP': (('instance_id', 'confirm'), ()),
            'RECONCILE': (('instance_id', 'confirm'), ()),
            'SCENARIO': (('scenario', 'confirm'), ()),
            'SIGNAL': (('instance_id', 'qty', 'unit', 'reason', 'confirm'), ('allow_reverse',)),
            'SUBMIT': (('intent', 'signal'), ()),
            'CLOSE': (('instance_id', 'confirm'), ('edge_bp', 'floor_bp', 'floor_enabled', 'rescue_usdt')),
            'END_OPEN': (('instance_id', 'confirm'), ()),
            'FUNDING': (('instance_id', 'confirm'), ()),
            'PAIR_BUDGET': (('instance_id', 'confirm', 'phase', 'rescue_usdt'), ()),
        }
        if not isinstance(action, str) or action not in allowed:
            raise Rejected('该操作不在离线许可内')
        required, optional = allowed[action]
        fields(data, ('action', *required), optional)
        if 'confirm' in required and data['confirm'] is not True:
            raise Rejected('该离线操作需要确认')
        if action == 'STEP':
            return self.step(data['instance_id'])
        if action == 'RECONCILE':
            return self.recover(data['instance_id'], actor=actor, request_id=request_id)

        def apply(state):
            now = self.clock()
            if action in ('IMPORT', 'IMPORT_TEXT'):
                if action == 'IMPORT':
                    package = data['package']
                else:
                    body = data['package_text']
                    if type(body) is not str:
                        raise Rejected('策略包文本必须是 JSON 字符串')
                    package = load_json(body.encode('utf-8'))
                count = len(state['definitions'])
                definition = registry.register(state, package)
                if len(state['definitions']) != count:
                    stored = state['definitions'][f"{definition['manifest']['strategy_id']}@{definition['manifest']['strategy_version']}"]
                    stored.update(created_at=now, created_by=actor or 'offline_operator')
                    event(state, now, 'REGISTER', '校验并注册固定版本，保持禁用', digest=definition['digest'], actor=actor or 'offline_operator')
                    return deepcopy(stored)
                return definition
            if action == 'CREATE':
                result = registry.create_instance(state, **{key: data[key] for key in required})
                instance = state['instances'][result['id']]
                self._bind(state, instance, self._definition(state, instance))
                instance.update(created_at=now, created_by=actor or 'offline_operator')
                event(state, now, 'CREATE', '创建禁用实例', instance=instance, actor=actor or 'offline_operator')
                return deepcopy(instance)
            if action == 'SUBMIT':
                if isinstance(data['intent'], dict):
                    instance = self._instance(state, data['intent'].get('instance_id'))
                    if managed_inventory.state_for(instance):
                        raise Rejected('这个实例由本机自动库存规则产生信号。')
                return self._record_proposal(state, data['intent'], data['signal'], now)
            if action == 'SCENARIO':
                value = data['scenario']
                if not isinstance(value, str) or value not in SCENARIOS:
                    raise Rejected('未知模拟情景')
                state.update(market_scenario=value, market_revision=state['market_revision'] + 1)
                instance = state['instances'].get(state['active_instance'])
                if value in ('disconnect', 'mismatch') and instance:
                    _freeze(state, now, '注入：模拟断线或账户差异', instance)
                event(state, now, 'SCENARIO', f'模拟情景 {value}', instance=instance, actor='offline_operator')
                return
            instance = self._instance(state, data['instance_id'])
            if action in ('START', 'PAUSE', 'STOP'):
                return self._scope_action(state, instance, action, now, actor=actor or 'offline_operator')
            if action == 'MIGRATE':
                if state['active_instance'] == instance['id'] or self._outstanding(state, instance) or ledger.exposure(state, instance):
                    raise Rejected('尚有活动席位或敞口，不能迁移或回滚')
                registry.migrate(state, instance['id'], data['version'], confirm=True, params=data.get('params'))
                self._bind(state, instance, self._definition(state, instance))
                event(state, now, 'MIGRATE', '固定新版本，保留旧版本历史事实', instance=instance, actor='offline_operator')
                return
            if action == 'SIGNAL':
                self._require_ready(state, instance)
                if instance['execution_model'] != 'target_position':
                    raise Rejected('该实例不接收目标仓位信号')
                if data['reason'] not in ('SIGNAL', 'STOP', 'TAKE', 'TIME'):
                    raise Rejected('未知退出条件')
                return self._direction_target(state, instance, qty=data['qty'], unit=data['unit'],
                                              reason=data['reason'], allow_reverse=data.get('allow_reverse', False), now=now)
            self._require_ready(state, instance, risk=False)
            if action == 'PAIR_BUDGET':
                intent = self._current(state, instance)
                phase = data['phase']
                if not intent or intent['kind'] != 'PAIRED' or not intent.get('group_id') or phase not in ('OPEN', 'CLOSE'):
                    raise Rejected('该操作需要正在执行的双腿阶段')
                pair = instance.get('paired') or {}
                if pair.get('phase') != phase or pair.get('plan_status') == 'COMPLETE':
                    raise Rejected('补救额度仅可调整当前双腿阶段。')
                limit = instance['params'].get('opening_rescue_limit_usdt' if phase == 'OPEN'
                                               else 'closing_rescue_limit_usdt', '0')
                amount = D(data['rescue_usdt'])
                if not ZERO <= amount <= min(D(limit), D(instance['budget_usdt']) / 2):
                    raise Rejected('补救预算超出固定实例阶段授权')
                budget = pair['budgets'][phase]
                if amount < D(budget['used']) + D(budget['reserved']):
                    raise Rejected('额度不能低于本阶段已用和在途预留之和。')
                try:
                    self._pair(state, instance, intent, now, action='PAIR_BUDGET',
                               closing=dict(phase=phase, rescue_usdt=str(amount)))
                except Exception as exc:
                    raise PairedUncertainty('双腿预算操作需要核对：' + str(exc)) from exc
                return
            if action == 'FUNDING':
                accounts = [key for key in instance['market_ids'] if state['accounts'][key]['product'] == 'PERP'
                            and ledger.owned(state, instance, state['accounts'][key])]
                if len(accounts) != 1:
                    raise Rejected('需要唯一有持仓的模拟合约账户')
                for kind, amount in (('FUNDING_ACTUAL', '0.24'), ('FUNDING_PREDICTED', '0.16')):
                    ledger.cashflow(state, flow_id='fixture-' + instance['id'], instance=instance,
                                    account_id=accounts[0], kind=kind, amount=amount, currency='USDT', now=now)
                event(state, now, 'FUNDING', '实际模拟流水与预测分开记账', instance=instance)
                return
            if action == 'END_OPEN':
                intent = self._current(state, instance)
                if not intent or intent['kind'] != 'PAIRED' or not intent.get('group_id'):
                    raise Rejected('当前没有已开始的双腿计划')
                try:
                    self._pair(state, instance, intent, now, action='END_OPEN')
                except Exception as exc:
                    raise PairedUncertainty('双腿结束开仓操作需要核对：' + str(exc)) from exc
                return
            if self._outstanding(state, instance) and instance['execution_model'] == 'target_position':
                raise Rejected('请先核对原委托')
            if instance['execution_model'] == 'target_position':
                prior = self._current(state, instance)
                if prior and prior['status'] not in FINISHED:
                    prior['status'] = 'SUPERSEDED'
                    if prior.get('group_id'):
                        state['groups'][prior['group_id']]['status'] = 'SUPERSEDED'
                return self._direction_target(state, instance, qty='0', unit='base', reason='STOP',
                                              allow_reverse=False, now=now)
            if instance['exposure_class'] == 'inventory_spread':
                if instance.get('unwind_requested'):
                    return
                if self._outstanding(state, instance):
                    raise Rejected('先核对现有订单，再处置库存')
                prior = self._current(state, instance)
                group = state['groups'].get(prior.get('group_id')) if prior else None
                if group and D(group['first_qty']) != D(group['hedged_qty']):
                    raise Rejected('须先配平或核对上一轮未决敞口')
                if ledger.exposure(state, instance) == 0:
                    raise Rejected('该实例没有需要处置的归属库存差额')
                if prior and prior['status'] not in FINISHED:
                    prior['status'] = 'SUPERSEDED'
                instance.update(status='STOPPED', unwind_requested=True, reason='等待独立市场的限价库存恢复')
                rule = managed_inventory.state_for(instance)
                if rule:
                    managed_inventory.stop(rule, 'STOPPED')
                event(state, now, 'UNWIND_AUTHORIZED', '停止新机会并确认限价恢复归属库存，无划转',
                      instance=instance, actor='offline_operator')
                return
            intent = self._current(state, instance)
            if intent is None or not intent.get('group_id'):
                raise Rejected('当前没有双腿计划')
            closing = dict(edge_bp=data.get('edge_bp', '-300'), floor_bp=data.get('floor_bp', '-350'),
                           floor_enabled=data.get('floor_enabled', True), rescue_usdt=data.get('rescue_usdt', '0'))
            limit = min(D(instance['params'].get('closing_rescue_limit_usdt', '0')), D(instance['budget_usdt']) / 2)
            if not ZERO <= D(closing['rescue_usdt']) <= limit:
                raise Rejected('平仓补救预算超出实例固定授权')
            try:
                self._pair(state, instance, intent, now, action='CLOSE', closing=closing)
            except Exception as exc:
                raise PairedUncertainty('双腿平仓操作需要核对：' + str(exc)) from exc
        return self.store.change(_record_request(apply, actor, request_id, data))
