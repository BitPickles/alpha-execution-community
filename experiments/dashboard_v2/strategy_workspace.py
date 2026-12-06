"""Durable Dashboard access to the strategy platform's isolated simulation ledger."""

from contextlib import contextmanager
from functools import lru_cache
import logging
import sqlite3
from threading import Event, RLock, Thread

from experiments.strategy_platform import inventory, ledger, managed_inventory, registry
from experiments.strategy_platform.contracts import (
    MAX_TTL, PACKAGE_FIELDS, ContractError, decimal_text, fields, identifier, load_json, run_package_tests, strategy_identifier, text,
    version_identifier,
)
from experiments.strategy_platform.platform import FINISHED, Platform, RequestConflict, planner_kind
from monitoring.process import instance_lock

from .adapter import as_iso, definition_view
from .fixtures import sample_package


_LOG = logging.getLogger(__name__)


class WorkspaceError(ContractError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


@lru_cache(maxsize=1)
def _native_available():
    try:
        from experiments.strategy_platform.native import execute
        return callable(execute)
    except (ImportError, OSError):
        return False


def _kind(manifest):
    actual = planner_kind(manifest)
    if manifest['allowed_intents'] != [actual]:
        return 'custom'
    return {'TARGET': 'directional', 'INVENTORY': 'inventory', 'PAIRED': 'paired'}.get(actual, 'custom')


def _summary(row):
    manifest = row['manifest']
    return dict(id=manifest['strategy_id'], version=manifest['strategy_version'], name=manifest['title'],
                kind=_kind(manifest), status=row['status'], digest=row['digest'],
                source='本机策略库' if row.get('created_by') else '内置模拟模板',
                createdAt=as_iso(row.get('created_at')), createdBy=row.get('created_by'), liveEnabled=False)


def _definition(row):
    package = {key: row[key] for key in PACKAGE_FIELDS}
    summary = _summary(row)
    definition = definition_view(package, digest=row['digest'], tests=run_package_tests(package),
                                 source=summary['source'], as_of=summary['createdAt'], status=row['status'])
    return dict(definition=definition | summary, package=package)


def _instance_summary(row, manifest):
    return {key: row[key] for key in ('id', 'strategy_id', 'version', 'definition_digest', 'name', 'params',
                                      'budget_usdt', 'status')} | dict(kind=_kind(manifest),
            createdAt=as_iso(row.get('created_at')), createdBy=row.get('created_by'), liveEnabled=False)


def _adapter_issue(instance, manifest):
    model = instance['execution_model']
    if model == 'multi_leg':
        return '这个多腿组合尚无本机模拟执行器。'
    if manifest['allowed_intents'] != [planner_kind(instance)]:
        return '这个版本已保存，本机执行器无法覆盖策略声明的全部意图。'
    inventory = instance['exposure_class'] == 'inventory_spread'
    expected = (ledger.DIRECTIONAL,) if model == 'target_position' else ledger.INVENTORY if inventory else ledger.PAIRED
    if instance['market_ids'] != [ledger.scope(market) for market in expected]:
        return '策略声明的市场和账户组合尚无本机模拟适配。'
    if (model == 'target_position' or inventory) and not _native_available():
        return '当前 Dashboard 环境缺少此策略所需的 Nautilus 模拟撮合组件。'
    return None


def _actions(instance, view, issue, working):
    if not working or issue:
        return []
    active = view['active_instance']
    if active and active != instance['id']:
        return []
    if view['recovery_required']:
        return ['RECONCILE'] if active == instance['id'] else []
    rule = managed_inventory.state_for(instance)
    if rule and rule['completed'] >= rule['limit']:
        if active == instance['id'] and ledger.D(instance['metrics'].get('exposure_usdt') or '0'):
            return [] if instance.get('unwind_requested') else ['CLOSE']
        return []
    if not active:
        return ['START']
    actions = ['PAUSE', 'STOP'] if instance['status'] == 'RUNNING' else ['START', 'STOP']
    if instance['execution_model'] == 'target_position':
        if instance['status'] == 'RUNNING':
            actions.append('TARGET')
        if instance['metrics'].get('actual_qty') and ledger.D(instance['metrics']['actual_qty']):
            actions.append('CLOSE')
    elif instance['exposure_class'] == 'inventory_spread':
        if ledger.D(instance['metrics'].get('exposure_usdt') or '0') and not instance['metrics'].get('inventoryHedge'):
            actions.append('CLOSE')
    elif instance['metrics'].get('plan_status') == 'HOLDING' and not instance['metrics'].get('closing'):
        actions.append('CLOSE')
    elif instance.get('current_intent') and instance['metrics'].get('phase') == 'OPEN':
        actions.append('END_OPEN')
    return actions


def _rescue_budget(instance, enabled):
    if planner_kind(instance) != 'PAIRED':
        return None
    metrics = instance['metrics']
    phase = metrics.get('phase')
    if phase not in ('OPEN', 'CLOSE') or metrics.get('plan_status') == 'COMPLETE':
        return None
    budget = metrics['budgets'][phase]
    cap_param = 'opening_rescue_limit_usdt' if phase == 'OPEN' else 'closing_rescue_limit_usdt'
    limit = min(ledger.D(instance['params'].get(cap_param, '0')), ledger.D(instance['budget_usdt']) / 2)
    return dict(phase=phase, limit=str(limit), **budget, canSet=enabled and limit > 0)


class StrategyWorkspace:
    def __init__(self, directory):
        # Registration and reads can share the ledger. Only a worker taking the
        # execution lock may mark active orders for restart recovery.
        self.platform = Platform(directory, recover_on_open=False)
        package = load_json(sample_package('managed_inventory'))
        def add_template(state):
            key = f"{package['manifest']['strategy_id']}@{package['manifest']['strategy_version']}"
            if key not in state['definitions']:
                registry.register(state, package)
        self.platform.store.change(add_template)
        self._wake = Event()
        self._stop = Event()
        self._serial = RLock()
        self._working = False
        self._worker_issue = None

    def list_strategies(self):
        state = self.platform.store.read()
        definitions = sorted((_summary(row) for row in state['definitions'].values()),
                             key=lambda row: (row['createdAt'] or '', row['id'], row['version']), reverse=True)
        instances = []
        for row in reversed(state['instances'].values()):
            manifest = state['definitions'][f"{row['strategy_id']}@{row['version']}"]['manifest']
            active = state['active_instance'] == row['id']
            instances.append(_instance_summary(row, manifest) | dict(
                active=active, recoveryRequired=active and state['recovery_required']))
        return dict(definitions=definitions, instances=instances, mode='OFFLINE_REPLAY', liveEnabled=False)

    def operating_state(self):
        state = self.platform.store.read()
        row = state['instances'].get(state['active_instance'])
        active = None
        if row is not None:
            reason = state['recovery_reason'] if state['recovery_required'] else row.get('reason')
            if self._worker_issue and self._worker_issue[0] == row['id']:
                reason = self._worker_issue[1]
            intent = state['intents'].get(row.get('current_intent'))
            active = dict(id=row['id'], name=row['name'], status=row['status'], reason=reason,
                          recoveryRequired=state['recovery_required'],
                          waitingForSignal=self._working and self._waiting_for_signal(row, intent and intent['status'])
                          and not state['recovery_required'])
            if managed_inventory.state_for(row):
                active['managedRule'] = managed_inventory.view(row)
            if intent and row.get('exposure_class') == 'inventory_spread':
                group = state['groups'].get(intent.get('group_id'))
                hedge = inventory.hedge_conditions(state,row,intent,group,self.platform.clock())
                if hedge:
                    active['inventoryHedge'] = hedge
        return dict(mode='OFFLINE_REPLAY', workerRunning=self._working, active=active)

    def register(self, package, *, actor):
        try:
            row = self.platform.action(dict(action='IMPORT', package=package), actor=text(actor, '操作身份', maximum=128))
        except registry.VersionConflict as exc:
            raise WorkspaceError(str(exc), 409) from exc
        return _definition(row)

    def get_strategy(self, strategy_id, version):
        key = f'{strategy_identifier(strategy_id)}@{version_identifier(version)}'
        state = self.platform.store.read()
        if key not in state['definitions']:
            raise WorkspaceError('策略库内没有这个版本。', 404)
        return _definition(registry.definition_for(state, strategy_id, version))

    def create_instance(self, body, *, actor):
        fields(body, ('strategy_id', 'version', 'name', 'params', 'budget_usdt', 'request_id'))
        options = {key: body[key] for key in ('strategy_id', 'version', 'name', 'params', 'budget_usdt')}
        try:
            instance = self.platform.action(dict(action='CREATE', **options), actor=actor, request_id=body['request_id'])
        except RequestConflict as exc:
            raise WorkspaceError(str(exc), 409) from exc
        return self.get_instance(instance['id'])

    def get_instance(self, instance_id):
        identifier(instance_id, '实例')
        view = self.platform.view()
        row = next((item for item in view['instances'] if item['id'] == instance_id), None)
        if row is None:
            raise WorkspaceError('找不到这个策略实例。', 404)
        definition = next(item for item in view['definitions'] if item['strategy_id'] == row['strategy_id']
                          and item['version'] == row['version'])
        issue = _adapter_issue(row, definition['manifest'])
        active = view['active_instance'] == instance_id
        mixed = definition['manifest']['allowed_intents'] != [planner_kind(row)]
        limited = mixed and active
        reason = issue or ('模拟后台尚未启动。' if not self._working else None)
        if not reason and view['active_instance'] and not active:
            reason = '另一个实例正在使用模拟执行席位。'
        if active:
            reason = reason or (view['recovery_reason'] if view['recovery_required'] else row.get('reason'))
            if self._worker_issue and self._worker_issue[0] == instance_id:
                reason = self._worker_issue[1]
        if limited and not view['recovery_required']:
            reason = ('本组沿用原双腿委托完成配平，可按本次价格设置平仓。此版本已停止新增风险。'
                      if row['bound_pair'] else '此版本已停止新增风险，可核对现有记录后停止实例。')
        orders = [order for order in view['orders'] if order['instance_id'] == instance_id]
        fills = [fill for fill in view['fills'] if fill['instance_id'] == instance_id]
        sim = dict(mode='OFFLINE_REPLAY', available=not bool(issue), workerRunning=self._working, active=active,
                   reason=reason, actions=_actions(row, view, issue, self._working),
                   snapshotId=view['snapshot_id'], observedAt=view['observed_at'], metrics=row['metrics'],
                   orderCount=len(orders), fillCount=len(fills), orders=orders[-10:], fills=fills[-10:],
                   recoveryRequired=active and view['recovery_required'], intentStatus=row.get('intent_status'))
        sim['exitOnly'] = bool(limited)
        if limited and self._working:
            if view['recovery_required']:
                sim['actions'] = ['RECONCILE']
            else:
                available = _actions(row, view, None, True)
                sim['actions'] = [action for action in available if action == 'STOP' or
                                  row['bound_pair'] and action in ('END_OPEN', 'CLOSE')]
        sim['markets'] = [{key: market[key] for key in ('venue', 'instrument', 'product')} for market in row['markets']]
        rule = managed_inventory.view(row)
        if rule is not None:
            sim['managedRule'] = rule
        source = 'MANAGED_INVENTORY' if rule else 'BUILTIN_REPLAY' if self.platform.replays_signals(row) else 'EXTERNAL'
        sim['signalInput'] = dict(source=source,
                                  maxAgeSeconds=definition['risk']['max_data_age_seconds'], maxTtlSeconds=MAX_TTL,
                                  runMode=row['run_mode'], intentKind=planner_kind(row) if not issue or row['bound_pair'] else None,
                                  waiting=self._working and active and not issue and not view['recovery_required']
                                  and self._waiting_for_signal(row, row.get('intent_status')))
        sim['rescueBudget'] = _rescue_budget(row, self._working and active and (not issue or row['bound_pair'])
                                            and not view['recovery_required'])
        schema = definition['manifest']['config_schema']['properties']
        captions = {key: schema[key].get('description', key) for key in row['params'] if key in schema}
        return dict(instance=_instance_summary(row, definition['manifest']) | dict(simulation=sim, parameterLabels=captions))

    def _waiting_for_signal(self, instance, intent_status):
        return (instance['status'] == 'RUNNING' and not instance.get('unwind_requested')
                and not managed_inventory.state_for(instance) and not self.platform.replays_signals(instance)
                and (not intent_status or intent_status in FINISHED))

    def simulate(self, instance_id, body, *, actor):
        if not isinstance(body, dict):
            raise WorkspaceError('模拟指令格式无效。')
        action = body.get('action')
        if action not in ('START', 'PAUSE', 'STOP', 'RECONCILE', 'END_OPEN', 'CLOSE', 'TARGET'):
            raise WorkspaceError('无法识别该模拟操作。')
        fields(body, ('action', 'request_id', *(('quantity',) if action == 'TARGET' else ())),
               ('edge_bp', 'floor_bp') if action == 'CLOSE' else ())
        request_id = identifier(body['request_id'], 'request_id')
        command = dict(action=action, instance_id=instance_id, confirm=True)
        if action == 'TARGET':
            command.update(action='SIGNAL', qty=decimal_text(body['quantity'], '目标数量'), unit='base', reason='SIGNAL')
        if action == 'CLOSE':
            for key in ('edge_bp','floor_bp'):
                if key in body:
                    command[key] = decimal_text(body[key], key)
        with self._serial:
            detail = self.get_instance(instance_id)['instance']
            if not self._working:
                raise WorkspaceError('模拟后台尚未启动。', 503)
            sim = detail['simulation']
            can_retire = (action in ('STOP', 'RECONCILE') and sim['exitOnly'] or
                          action in ('CLOSE', 'END_OPEN') and sim['signalInput']['intentKind'] == 'PAIRED')
            if not sim['available'] and not can_retire:
                raise WorkspaceError(sim['reason'], 409)
            if action == 'CLOSE':
                paired = sim['signalInput']['intentKind'] == 'PAIRED'
                thresholds = {'edge_bp', 'floor_bp'}.intersection(body)
                if paired and len(thresholds) != 2:
                    raise WorkspaceError('请设置本次模拟平仓的目标边际和边际底线。')
                if not paired and thresholds:
                    raise WorkspaceError('这个执行模型不使用双腿平仓边际。')
            try:
                self.platform.action(command, actor=actor, request_id=request_id)
            except (RequestConflict, ledger.Rejected) as exc:
                raise WorkspaceError(str(exc), 409) from exc
            self._worker_issue = None
            self._wake.set()
            return self.get_instance(instance_id)

    def set_rescue_budget(self, instance_id, body, *, actor):
        fields(body, ('phase', 'rescue_usdt', 'request_id'))
        if body['phase'] not in ('OPEN', 'CLOSE'):
            raise WorkspaceError('请选择本组开仓或平仓阶段。')
        amount = decimal_text(body['rescue_usdt'], '补救额度', low=ledger.ZERO)
        with self._serial:
            if not self._working:
                raise WorkspaceError('模拟后台尚未启动。', 503)
            try:
                self.platform.action(dict(action='PAIR_BUDGET', instance_id=identifier(instance_id,'实例'),
                                          confirm=True, phase=body['phase'], rescue_usdt=amount),
                                     actor=actor, request_id=identifier(body['request_id'], 'request_id'))
            except (RequestConflict, ledger.Rejected) as exc:
                raise WorkspaceError(str(exc), 409) from exc
            self._wake.set()
            return self.get_instance(instance_id)

    def submit_proposal(self, instance_id, body, *, actor):
        fields(body, ('signal', 'intent'))
        if any(not isinstance(body[key], dict) or body[key].get('instance_id') != instance_id for key in body):
            raise WorkspaceError('提案和信号必须属于选中的实例。')
        with self._serial:
            simulation = self.get_instance(instance_id)['instance']['simulation']
            if not self._working:
                raise WorkspaceError('模拟后台尚未启动。', 503)
            if not simulation['available']:
                raise WorkspaceError(simulation['reason'], 409)
            try:
                proposal = self.platform.action(dict(action='SUBMIT', **body), actor=actor)
            except ledger.Rejected as exc:
                raise WorkspaceError(str(exc), 409) from exc
            self._wake.set()
            return dict(intentId=proposal['id'], status=proposal['status'], **self.get_instance(instance_id))

    def _advance(self):
        state = self.platform.store.read()
        key = state['active_instance']
        if key is None:
            return 30
        row = state['instances'][key]
        if state['recovery_required']:
            self.platform.recover(key)
            return .5
        definition = state['definitions'][f"{row['strategy_id']}@{row['version']}"]
        if _adapter_issue(row, definition['manifest']) and not self.platform.bound_pair(state, row):
            return 30
        intent = state['intents'].get(row.get('current_intent'))
        if self._waiting_for_signal(row, intent and intent['status']):
            return 30
        rule = managed_inventory.state_for(row)
        if rule and not row.get('unwind_requested') and (not intent or intent['status'] in FINISHED):
            if row['status'] != 'RUNNING' or rule['next_at'] is None:
                return 30
            remaining = rule['next_at'] - self.platform.clock()
            if remaining > 0:
                return min(remaining, 60)
        paired = row.get('paired', {})
        if paired.get('plan_status') == 'HOLDING' and not paired.get('closing'):
            return 30
        if row['status'] != 'RUNNING' and not intent and not row.get('unwind_requested'):
            return 30
        self.platform.step(key)
        if rule and not row.get('unwind_requested'):
            latest = managed_inventory.state_for(self.platform.store.read()['instances'][key])
            if latest['next_at'] is not None:
                return max(.05, min(60, latest['next_at'] - self.platform.clock()))
        # Original order acknowledgement and hedging are local events. A
        # strategy waiting solely for a price condition can be checked less often.
        if paired.get('plan_status') in {'WAIT_OPEN', 'WAIT_CLOSE'}:
            return 3
        return .7 if rule or paired or not row.get('reason') else 2

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                with self._serial:
                    delay = self._advance()
                    self._worker_issue = None
            except (ValueError, ArithmeticError, OSError, RuntimeError, sqlite3.Error) as exc:
                try:
                    key = self.platform.store.read()['active_instance']
                except (OSError, ValueError, sqlite3.Error):
                    key = None
                reason = str(exc) if isinstance(exc, ledger.Rejected) else '模拟后台暂时无法核对状态，稍后会重试。'
                self._worker_issue = (key, reason) if key else None
                _LOG.warning('strategy_simulation_waiting')
                delay = 15
            if not self._stop.is_set():
                self._wake.wait(delay)

    @contextmanager
    def workers(self):
        with instance_lock(self.platform.directory / 'workspace-worker.lock'):
            self.platform.store.change(self.platform._boot)
            self._stop.clear()
            self._working = True
            worker = Thread(target=self._run, name='strategy-simulation', daemon=True)
            worker.start()
            try:
                yield
            finally:
                self._stop.set()
                self._wake.set()
                worker.join()
                self._working = False
