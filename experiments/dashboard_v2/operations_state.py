"""Bounded, read-only operating facts shared by the Dashboard and its Agent tools."""

import math
import re
import sqlite3
from time import time
from urllib.parse import quote

from monitoring.contracts import Problem, load
from monitoring.incidents import LOCAL_SIMULATION_SOURCE, MAX_INCIDENT_AGE
from monitoring.reports import platform
from .m4_strategy_evidence import strategy_evidence
from .m4_read_observation import public_read_receipt, receipt_scope
from .m4_group_ledger import public_group_records
from .m4_original_reads import GROUP, REVISION
from .operations_groups import group_details, remainder_diagnostic
from .strategy_progress import M4_EXECUTION_MS, execution_progress, strategy_binding


LIMIT = 40
M4_PLAN = 'm4-openai'
# The M4 dashboard expires its heartbeat at 15 s and its account sample at 30 s.
M4_HEARTBEAT_MS = 15_000
M4_ACCOUNT_MS = 30_000
LOCAL_FAILURES = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, Problem)
ACTIVE = {'EXECUTING', 'PARTIALLY_HEDGED', 'WAITING', 'PAUSED'}
LABELS = {'terminal': '本机模拟执行', 'monitoring': '监控事件', 'm4': '本机实盘执行', 'strategies': '本机策略模拟'}
RISK_TITLES = {'EXPOSURE': '全平台未配平敞口', 'ORDER_UNKNOWN': '订单结果待核对',
               'CORE_UNAVAILABLE': '核心服务失联', 'PROTECTION': '核心风险保护待核对',
               'DATA_DEGRADED': '关键数据链路降级'}


def _now(now_ms):
    """Sample after reading a source so a concurrent heartbeat can belong to this snapshot."""
    return int(time() * 1000) if now_ms is None else now_ms


def _ms(seconds):
    return int(seconds * 1000) if type(seconds) in (int, float) and math.isfinite(seconds) else None


def _fresh(stamp, now, window):
    return type(stamp) is int and 0 <= now - stamp <= window


def _source(name, quality, observed=None, **extra):
    return dict(label=LABELS[name], quality=quality, observedAt=observed, **extra)


def _pick(row, names):
    return {key: row.get(key) for key in names}


def _number(value):
    if isinstance(value, str) and len(value) <= 64 and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value):
        return value
    if type(value) is int:
        return value if value.bit_length() <= 200 else None
    return value if type(value) is float and math.isfinite(value) else None


def _code(value):
    return value if isinstance(value, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,95}', value) else None


def _action(label, href):
    return dict(label=label, href=href)


def _plan_href(plan_id):
    return '#trade-plan/' + quote(plan_id, safe='')


def _progress(group, legs, reconciled):
    if not group:
        return None
    first = group['first_leg']
    symbol = legs.get(first, {}).get('symbol') or ''
    return dict(group=group['id'], unit=symbol.split('/')[0] or None,
                firstFilled=group['first_qty'] if reconciled else None, hedged=group['hedged_qty'] if reconciled else None,
                remaining=group['unpaired_qty'] if reconciled else None,
                since=_ms(group.get('unpaired_since')), reconciled=reconciled)


def _local_plan(row, current):
    group = row.get('group_progress') or {}
    reconciled = current and row.get('reconciled') is True
    state = row['status']
    if not current:
        actor, next_step = 'UNKNOWN', '模拟执行心跳待核对'
    elif group.get('returning') or group.get('checking'):
        actor, next_step = 'SYSTEM', '后台正在核对本组原单'
    elif group.get('owner') == 'USER':
        actor, next_step = 'USER', '本组已由你接管'
    elif group.get('review'):
        actor, next_step = 'USER', '配平保护需要复核'
    elif state in ('EXECUTING', 'PARTIALLY_HEDGED'):
        actor, next_step = 'SYSTEM', '后台正在核对原单和配平进度'
    elif state == 'WAITING':
        actor, next_step = 'SYSTEM', '后台等待策略条件'
    else:
        actor, next_step = 'IDLE', {'PAUSED': '计划已暂停', 'DRAFT': '草稿已保存',
                                    'HEDGED': '此阶段已配平'}.get(state, '查看计划记录')
    return dict(id=row['id'], source='terminal', title=row['name'], state=state, actor=actor,
                detailTool='get_trading_plan', detailArguments={'id': row['id']},
                nextStep=next_step, action=_action('查看计划', _plan_href(row['id'])),
                phase=row.get('phase'), revision=row.get('revision'), marketSource=row.get('market_source'),
                progress=_progress(group, row.get('legs') or {}, reconciled), reconciled=reconciled)


def _terminal_summary(runtime, now_ms):
    if runtime is None:
        return _source('terminal', 'NOT_CONNECTED'), [], [], []
    snapshot = runtime.execution_snapshot()
    if snapshot['mode'] != 'SIMULATION' or snapshot['live_enabled'] is not False:
        raise ValueError('unexpected terminal source')
    worker = snapshot['worker']
    stamp = _ms(worker.get('last_tick'))
    current = worker['status'] == 'RUNNING' and _fresh(stamp, _now(now_ms), 6000)
    source = _source('terminal', 'FRESH' if current else 'STALE' if stamp is not None else 'UNKNOWN',
                     stamp, mode='SIMULATION', worker=worker['status'])
    plans = [_local_plan(p, current) for p in snapshot['plans']]
    active = [p for p, original in zip(plans, snapshot['plans']) if original.get('confirmed_at') is not None
              and p['state'] in ACTIVE]
    risks = []
    for item in snapshot['risks']:
        failed = item.get('protection') == 'FAILED'
        plan_id = item['plan_id']
        title = ('双腿配平保护失效' if failed else RISK_TITLES['ORDER_UNKNOWN']
                 if item['kind'] == 'ORDER_UNKNOWN' else '双腿配平待核对')
        risks.append(dict(id=f"phase3-{item['kind'].lower()}-{plan_id}", source='terminal', origin=source['label'],
                          planId=plan_id, severity='P0' if failed else 'P1', title=title,
                          observed=_ms(item.get('observed_at')), ack=False, href=_plan_href(plan_id),
                          intervention=failed and current, exposureUsdt=item.get('unpaired_usdt') if current else None))
    if worker['status'] in {'DEGRADED', 'STALE'} or worker['status'] == 'RUNNING' and not current:
        risks.append(dict(id='phase3-simulation-worker', source='terminal', origin=source['label'],
                          severity='P1', title='模拟执行状态待核对', observed=stamp, ack=False,
                          href='#trade-terminal'))
    if current:
        for account in snapshot['accounts']:
            if account['status'] == 'HIGH_RISK':
                risks.append(dict(id='account-' + account['id'], source='terminal', origin=source['label'],
                                  severity='P1', title=(account.get('name') or account['venue']) + ' 账户高风险',
                                  observed=_ms(account.get('observed_at')), ack=False, href='#trade-terminal/accounts'))
    return source, active, plans[:LIMIT], risks


def _monitor_summary(runtime, now_ms):
    if runtime is None:
        return _source('monitoring', 'NOT_CONNECTED'), [], 0
    # Keep the risk preview short, but retain every open incident that needs an owner decision.
    with runtime.database.connect(read=True) as db:
        rows = db.execute("""WITH ranked AS (
                                SELECT id,source,level,type,ack_at,observed_at,body,COUNT(*) OVER () AS total,
                                       ROW_NUMBER() OVER (ORDER BY level,ack_at IS NOT NULL,changed_at DESC,id) AS position
                                FROM incidents WHERE status='OPEN' AND level IN ('P0','P1'))
                             SELECT * FROM ranked WHERE position<=? OR json_type(body,'$.intervention')='true'
                             ORDER BY position""", (LIMIT,)).fetchall()
        now = _now(now_ms)
        state = platform(db, now, runtime.mode == 'FIXTURE')
    source = _source('monitoring', 'AVAILABLE', mode=runtime.mode, readAt=now,
                     platform=dict(mode=state['mode'], quality=state['quality'], observedAt=state['observed_at']))
    risks = []
    for item in rows:
        body = load(item['body'])
        origin = (LABELS['terminal'] if item['source'] == LOCAL_SIMULATION_SOURCE else
                  '监控模拟事件' if runtime.mode == 'FIXTURE' else source['label'])
        fresh = _fresh(item['observed_at'], now, MAX_INCIDENT_AGE)
        risks.append(dict(id=item['id'], source='monitoring', origin=origin, severity=item['level'],
                          title=RISK_TITLES.get(item['type'], '待处理风险事件'), observed=item['observed_at'],
                          quality=body.get('quality') if fresh else 'STALE', ack=item['ack_at'] is not None,
                          intervention=body.get('intervention') is True, href='#monitor-event/' + quote(item['id'], safe=''),
                          exposureUsdt=body.get('amount_usdt') if fresh and body.get('quality') == 'VERIFIED' else None))
    return source, risks, rows[0]['total'] if rows else 0


def validate_m4_observation(data):
    if (type(data) is not dict or type(data.get('schema')) is not int or data['schema'] != 1
            or data.get('source') != 'M4_SIGNED_SPOT_RUNTIME'
            or not re.fullmatch('[a-f0-9]{40}', data.get('sourceRevision') or '')
            or type(data.get('lastSampleAtMs')) is not int
            or data.get('mode') not in ('PROTECTED_READ_ONLY', 'PROTECTED_EXECUTION')
            or type(data.get('liveEnabled')) is not bool or type(data.get('writeEnabled')) is not bool
            or data['writeEnabled'] and not data['liveEnabled']
            or data['mode'] == 'PROTECTED_READ_ONLY' and (data['liveEnabled'] or data['writeEnabled'])):
        raise ValueError('unrecognized protected observation')
    for key in ('unfinishedPair', 'operator', 'accounts'):
        if data.get(key) is not None and type(data[key]) is not dict:
            raise ValueError('invalid observation state')
    if any(type(item) is not dict for item in (data.get('recentFills') or [])):
        raise ValueError('invalid fills')
    return data


def original_read_failure(data):
    """Keep the bounded failed GET fact from the native runtime or its public projection."""
    failure = data.get('lastReadFailure')
    if type(failure) is dict:
        if failure.get('operation') != 'original-order':
            return None
    else:
        failure = data.get('lastRequestFailure')
        if (type(failure) is not dict or failure.get('method') != 'GET' or
                (failure.get('venue'), failure.get('endpoint')) not in (
                    ('bitget', '/api/v3/trade/order-info'), ('gate', '/api/v4/spot/orders/{order_id}'))):
            return None
    code, stamp = failure.get('httpStatus'), failure.get('atMs')
    sample = data.get('lastSampleAtMs')
    if (failure.get('venue') not in ('bitget', 'gate') or type(code) is not int or not 400 <= code <= 599 or
            type(stamp) is not int or type(sample) is not int or not 0 < stamp <= sample < 2**53):
        return None
    result = dict(venue=failure['venue'], operation='original-order', httpStatus=code, atMs=stamp)
    if 'group' in failure:
        if not isinstance(failure['group'],str) or not re.fullmatch('grp-[a-f0-9]{20}',failure['group']):
            return None
        result['group'] = failure['group']
    return result


def _m4_summary(runtime, now_ms, live_strategies=None, read_strategy_progress=None):
    data = validate_m4_observation(runtime.read_observation())
    source, task, data = observed_execution(data, _now(now_ms))
    live = task.get('executionProgress')
    if live and live_strategies is not None:
        try:
            name = live_strategies.active_name(live['strategyId'], live['strategyRevision'])
            if name:
                task['title'] = name
                if read_strategy_progress is not None:
                    result = read_strategy_progress(live['strategyId'])
                    if (result['id'],result['revision']) == (live['strategyId'],live['strategyRevision']):
                        _apply_strategy_progress(task, result.get('execution') or {})
        except LOCAL_FAILURES:
            pass  # A missing catalogue label must not hide a pending order or an owner action.
    return source, task, data


def observed_execution(data, now):
    """Interpret one validated sample for both the overview and the matching strategy."""
    stamp = data['lastSampleAtMs']
    current = _fresh(stamp, now, M4_HEARTBEAT_MS)
    execution_current = _fresh(stamp, now, M4_EXECUTION_MS)
    stopped = data.get('state') == 'STOPPED'
    account_ok = (current and not stopped and _fresh(data.get('accountObservedAtMs'), now, M4_ACCOUNT_MS)
                  and type(data.get('accounts')) is dict
                  and all(data['accounts'].get(venue) in ('已核对', '有挂单') for venue in ('bitget', 'gate')))
    pending = data.get('unfinishedPair') or {}
    original_unknown = pending.get('state') == 'ORIGINAL_ORDER_UNKNOWN'
    account_ok = account_ok and not original_unknown
    group_current = account_ok and execution_current
    execution_state = 'STOPPED' if stopped else _code(data.get('executionState'))
    source = _source('m4', 'FRESH' if current else 'STALE', stamp, mode=data['mode'],
                     revision=data['sourceRevision'], executionState=execution_state if execution_current else None,
                     executionQuality='FRESH' if execution_current else 'STALE',
                     accountQuality='FRESH' if account_ok else 'UNKNOWN',
                     accountObservedAt=data.get('accountObservedAtMs') if type(data.get('accountObservedAtMs')) is int else None,
                     exposureUsdt=_number(data.get('exposureUsdt')) if account_ok else None,
                     exposureQuantity=_number(data.get('exposureQuantity')) if account_ok else None)
    group = pending.get('group')
    source['strategyEvidence'] = strategy_evidence(data, now, current=current, execution_current=execution_current)
    source['strategyEvidence']['ownerSettings'] = '#strategy/m4-openai-spot/rules'
    operator = data.get('operator') or {}
    recovery = operator.get('recovery') or {}
    job = operator.get('job') or {}
    hedge = pending.get('hedge') or {}
    if any(type(record) is not dict for record in (recovery, job, hedge)):
        raise ValueError('invalid operator state')
    if pending and group is None:
        # Older native versions published the active alias only inside the same snapshot's recovery record.
        group = recovery.get('group')
    group = group if isinstance(group, str) and re.fullmatch('grp-[0-9a-f]{20}', group) else None
    if not group or group != recovery.get('group'):
        recovery = {}
    owner = recovery.get('controlledBy') if group and group == recovery.get('group') else None
    failure = original_read_failure(data)
    route, label = ('#group/' + group, '查看本组处理') if group else ('#records', '查看交易记录')
    if not execution_current:
        actor = 'UNKNOWN'
        next_step = '本机实盘观测待更新，上次仍有未结组' if pending else '本机实盘观测待更新'
    elif stopped and pending:
        actor, next_step = 'USER', '交易服务已停止，恢复后需核对本组原单'
    elif stopped and data.get('balanceMismatch'):
        actor, next_step = 'USER', '交易服务已停止，上次余额差异待核对'
        route, label = '#overview/live', '打开恢复操作并核对流水'
    elif stopped:
        actor, next_step = 'IDLE', '交易服务已停止'
    elif original_unknown:
        retry = data.get('nextReadRetryAtMs')
        actor = 'SYSTEM' if owner == 'SYSTEM' or type(retry) is int and retry >= now else 'UNKNOWN'
        if owner == 'USER':
            actor = 'USER'
        next_step = '按原单身份核对交易所回报'
    elif job.get('status') in ('CHECKING', 'WAITING'):
        actor, next_step = 'SYSTEM', '后台正在处理已提交的操作'
    elif owner == 'USER':
        actor, next_step = 'USER', '本组已由你接管'
    elif data.get('balanceMismatch'):
        actor, next_step = 'USER', '交易所余额与账本待核对'
        route, label = '#overview/live', '打开恢复操作并核对流水'
    elif pending and (recovery.get('action') in ('ATTEMPT_CONSUMED', 'REVIEW_REQUIRED', 'REVIEW_ENDED_HEDGE')
                      or owner == 'WAITING' and recovery.get('canResumeHedge') is True):
        actor, next_step = 'USER', '本组配平等待处理'
    elif data.get('durableHalt') or data.get('executionState') == 'FROZEN':
        actor, next_step = 'UNKNOWN', '策略已冻结，查看后台给出的原因'
    elif pending:
        actor, next_step = ('SYSTEM', '后台处理本组配平') if owner == 'SYSTEM' else ('UNKNOWN', '等待后台确认本组处理方式')
    elif operator.get('preference') == 'PAUSED':
        actor, next_step = 'IDLE', '策略已暂停或停止'
    elif data.get('executionState') == 'WAITING':
        actor, next_step = 'SYSTEM', '后台等待策略条件'
    else:
        actor, next_step = 'UNKNOWN', '等待后台确认执行状态'
    action = dict(label=label, href=route, route=route)
    name = data.get('strategy')
    task = dict(id=M4_PLAN, source='m4', title=name if type(name) is str and len(name) <= 100 else '本机实盘策略',
                detailTool='get_trading_plan', detailArguments={'id': M4_PLAN},
                state=source['executionState'] or 'UNKNOWN', actor=actor, nextStep=next_step, action=action,
                reason=_code(data.get('durableHalt') or data.get('executionReason')), reconciled=group_current,
                progress=dict(group=group, firstFilled=_number(pending.get('confirmedFirstFill')) if group_current else None,
                              hedged=_number(hedge.get('confirmedHedgeFill')) if group_current else None,
                              remaining=_number(hedge.get('remainingQty')) if group_current else None,
                              unit=None, reconciled=group_current) if pending else None)
    if original_unknown and group and recovery.get('group') == group:
        venue, side = pending.get('firstVenue'), pending.get('firstSide')
        quantity = _number(pending.get('confirmedFirstFill'))
        if venue in ('gate', 'bitget') and side in ('BUY', 'SELL') and quantity is not None and float(quantity) > 0:
            task['progress']['reportedFirstFill'] = dict(venue=venue, side=side, quantity=quantity, observedAtMs=stamp)
        if failure and failure.get('group', group) == group:
            belongs = failure.get('group') == group
            task['originalReadFailure'] = dict(failure, scope='GROUP' if belongs else 'RUNTIME')
            venue = 'Bitget' if failure['venue'] == 'bitget' else 'Gate'
            task['nextStep'] += f"。{'本组' if belongs else '后台'}最近一次 {venue} 原单查询返回 HTTP {failure['httpStatus']}"
            if not belongs:
                task['nextStep'] += '，归属待核对'
    scope = receipt_scope(data)
    if scope:
        task['detailArguments'] = dict(id=scope[0], source_revision=scope[1])
        remainder = remainder_diagnostic(data, scope) if execution_current and not stopped else None
        if remainder and not group_current and remainder.get('previousDispatch'):
            remainder = {name: remainder[name] for name in ('group', 'sourceRevision', 'venue', 'symbol', 'side', 'previousDispatch')}
            remainder['state'] = 'BLOCKED_BEFORE_TRANSPORT'
        if remainder is not None and (group_current or remainder['state'] in ('SUBMIT_ATTEMPTED', 'BLOCKED_BEFORE_TRANSPORT')):
            task['remainder'] = remainder
            if remainder['state'] in ('OWNER_REVIEW','BELOW_MINIMUM'):
                # The native worker verified both originals and net fees before publishing this buy quantity.
                task['progress'].update(firstFilled=remainder['firstFilled'], hedged=remainder['secondFilled'],
                                        remaining=remainder['quantity'])
            if remainder['state'] == 'OWNER_REVIEW':
                instruction = ('上次补单在本机发送前被拦截。请在本组页面重新核对同一笔补单的数量和原限价。'
                               if remainder.get('previousDispatch') else
                               '两腿原单已终结，请在本组页面复核已成交数量、剩余补买数量和限价。')
                task.update(actor='USER', nextStep=instruction)
            elif remainder['state'] == 'BELOW_MINIMUM':
                task.update(actor='USER', nextStep=(
                    f"按原限价 {remainder['limit']} USDT，剩余 {remainder['quantity']} 的金额为 {remainder['notionalUsdt']} USDT，"
                    f"低于策略单笔最低额 {remainder['minLegUsdt']} USDT。当前只能复查两腿已终结的原单。"
                    "行情变化时仍按原限价计算。交易所更正已成交数量或手续费记录后，系统才会重新核算余量。"))
            elif remainder['state'] == 'NO_EXACT_QUANTITY':
                task['progress'].update(firstFilled=remainder['firstFilled'],hedged=remainder['secondFilled'],
                                        remaining=remainder['netRemaining'])
                buy_asset,sell_asset = ('PREOPAI','OPENAI') if remainder['venue']=='bitget' else ('OPENAI','PREOPAI')
                task.update(actor='USER',nextStep=(
                    f"卖出腿基币手续费 {remainder['sellBaseFee']} {sell_asset}，买入腿基币手续费 {remainder['buyBaseFee']} {buy_asset}。"
                    f"本组尚需净买回 {remainder['netRemaining']} {buy_asset}。"
                    f"原委托最多还可补买 {remainder['originalRemainingCap']}，数量步长 {remainder['quantityGrid']}，"
                    f"每买入 1 单位预计净入 {remainder['netBuyFactor']}。原范围内没有能精确配平的数量。"
                    "本组保持暂停，可复查原单、实际手续费和账户。"))
            elif remainder['state'] == 'BLOCKED_BEFORE_TRANSPORT':
                task.update(nextStep='上次补单在本机发送前被拦截。本组等待原单和账户重新核对，可在本组页面查看进度。')
            else:
                task.update(nextStep='本组已记录余量补单的发送尝试，目前只能按这笔原单核对最终回报。')
        task['originalReadReceipt'] = public_read_receipt(data.get('originalReadReceipt'), scope, now_ms=now)
        task['groupLedger'] = public_group_records(data.get('groupLedger'), scope, now_ms=now)
        task['groupLedgerHref'] = '#group/' + scope[0]
    binding = strategy_binding(operator)
    if binding:
        href = '#live-strategies/' + binding['id']
        if task['action']['href'] == '#records':
            task['action'] = dict(label='查看策略进度', href=href, route=href)
        source['strategyEvidence']['ownerSettings'] = href
        task['executionProgress'] = execution_progress(data, source, task, binding)
    return source, task, data


def _strategy_summary(workspace, now_ms):
    if workspace is None:
        return _source('strategies', 'NOT_CONNECTED'), None
    state = workspace.operating_state()
    if state['mode'] != 'OFFLINE_REPLAY':
        raise ValueError('unexpected strategy source')
    worker = state['workerRunning'] is True
    source = _source('strategies', 'AVAILABLE', mode='OFFLINE_REPLAY', readAt=_now(now_ms), workerRunning=worker)
    row = state['active']
    if row is None:
        return source, None
    if not re.fullmatch('[a-f0-9]{32}', row['id']):
        raise ValueError('invalid strategy instance')
    rule = row.get('managedRule') or {}
    if not worker:
        actor, step = 'UNKNOWN', '模拟后台未运行，本次进展待核对'
    elif row.get('inventoryHedge'):
        hedge = row['inventoryHedge']
        actor, step = 'SYSTEM', hedge['nextStep']
    elif row.get('recoveryRequired'):
        actor, step = 'SYSTEM', '后台正按原单恢复本次模拟'
    elif rule.get('status') == 'SETTLING':
        actor, step = 'SYSTEM', '后台正在核对本轮两腿的模拟成交'
    elif row['status'] == 'RUNNING':
        actor = 'SYSTEM'
        step = {'WAITING_MARKET': rule.get('reason') or '等待库存与净价差满足条件',
                'SCHEDULED': '等待下一次库存价差检查'}.get(rule.get('status'))
        if step is None:
            step = '等待策略信号' if row.get('waitingForSignal') else '按已保存的策略配置推进'
    elif rule.get('status') == 'COMPLETE':
        actor, step = 'IDLE', '已达到成交轮数上限，模拟库存保留在对应账户'
    elif row['status'] == 'STOPPED':
        actor, step = 'IDLE', '模拟策略已停止，仍在管理此实例的归属仓位'
    else:
        actor, step = 'IDLE', '模拟策略已暂停，执行席位仍由本实例占用'
    return source, dict(id=row['id'], source='strategies', title=row['name'], state=row['status'], actor=actor,
                        nextStep=step, reason=row.get('reason'), detailTool='get_strategy_instance',
                        detailArguments={'id': row['id']},
                        action=_action('查看模拟策略', '#strategy/workspace%3A' + row['id'] + '/overview'))


def _apply_strategy_progress(task, execution):
    progress = execution.get('progress') or {}
    if not progress:
        bound = task.get('executionProgress') or {}
        if execution.get('state') == 'UNKNOWN' and bound:
            task.update(strategyId=bound['strategyId'],strategyRevision=bound['strategyRevision'],
                        state='UNKNOWN',actor='UNKNOWN',executionProgress=None,progress=None,reconciled=False,
                        reason=None,displayLabel=execution.get('displayLabel','当前状态待核对'),
                        nextStep=execution.get('displayReason') or '等待本策略的最新执行回报。',
                        action=_action('查看策略进度','#live-strategies/'+bound['strategyId']))
        return
    task.update(executionProgress=progress, displayLabel=progress.get('displayLabel',progress.get('label')),
                strategyId=progress['strategyId'],strategyRevision=progress['strategyRevision'],
                state=progress['stage'],actor=progress['actor'],reason=progress.get('reason'))
    if progress.get('summary'):
        task['nextStep'] = progress['summary']
    if progress.get('action'):
        task['action'] = progress['action']
    elif not progress.get('group'):
        task['action'] = _action('查看策略进度','#live-strategies/'+progress['strategyId'])


def _live_tasks(observations, primary):
    bound = (primary or {}).get('executionProgress') or {}
    for identifier,revision,name,execution in observations:
        if (bound.get('strategyId'),bound.get('strategyRevision')) == (identifier,revision):
            _apply_strategy_progress(primary,execution)
            continue
        progress = execution.get('progress') or {}
        stage = progress.get('stage') or execution.get('state') or 'UNKNOWN'
        group = progress.get('group') or {}
        group_id = group.get('group')
        if not isinstance(group_id,str) or not GROUP.fullmatch(group_id):
            group_id = None
        actor = progress.get('actor') or ('UNKNOWN' if stage=='UNKNOWN' else 'IDLE')
        href = '#trades/'+identifier+'/'+group_id if group_id else '#live-strategies/'+identifier
        args = {'scope':identifier}
        if group_id:
            args['group'] = group_id
        yield dict(id=identifier,strategyId=identifier,strategyRevision=revision,source='live',title=name,
                   state=stage,actor=actor,displayLabel=execution.get('displayLabel') or progress.get('displayLabel') or progress.get('label'),
                   nextStep=execution.get('displayReason') or progress.get('summary') or progress.get('label') or '等待本策略的执行回报',
                   executionProgress=progress or None, progress=group or None,reconciled=group.get('reconciled'),
                   action=progress.get('action') or _action('查看策略进度',href),
                   detailTool='list_live_trades',detailArguments=args,observedAtMs=execution.get('observedAtMs'))


def operations_status(terminal=None, monitoring=None, *, native_runtime=None, strategy_workspace=None, live_strategies=None,
                      read_active_strategies=None, now_ms=None, task_offset=0, attention_offset=0):
    try:
        sim, tasks, recent, local_risks = _terminal_summary(terminal, now_ms)
    except LOCAL_FAILURES:
        sim, tasks, recent, local_risks = _source('terminal', 'UNAVAILABLE'), [], [], []
    try:
        monitor, recorded_risks, recorded_count = _monitor_summary(monitoring, now_ms)
    except LOCAL_FAILURES:
        monitor, recorded_risks, recorded_count = _source('monitoring', 'UNAVAILABLE'), [], 0
    production, strategy = None, None
    if native_runtime is not None:
        try:
            production, strategy, _ = _m4_summary(native_runtime, now_ms, live_strategies)
        except LOCAL_FAILURES:
            production = _source('m4', 'UNAVAILABLE')
    try:
        strategy_source, active_strategy = _strategy_summary(strategy_workspace, now_ms)
    except LOCAL_FAILURES:
        strategy_source, active_strategy = _source('strategies', 'UNAVAILABLE'), None
    independent = [row for row in (strategy, active_strategy) if row is not None]
    live_quality = None
    live_summary = None
    if read_active_strategies is not None:
        try:
            observations = read_active_strategies()
            independent.extend(_live_tasks(observations,strategy))
            stages = [(execution.get('progress') or {}).get('stage') or execution.get('state')
                      for _,_,_,execution in observations]
            channels = [dict(id=key, name=name, state=execution.get('openingChannel','UNKNOWN'),
                             reason=execution.get('openingReason'), validUntilMs=execution.get('validUntilMs'))
                        for key,_,name,execution in observations]
            live_summary = dict(total=len(stages),needsOwner=stages.count('NEEDS_OWNER'),
                                unknown=sum(stage in ('UNKNOWN',None) for stage in stages),channels=channels)
            live_quality = 'AVAILABLE'
        except LOCAL_FAILURES:
            live_quality = 'UNAVAILABLE'
    recorded = {r['id'] for r in recorded_risks}
    risks = recorded_risks + [r for r in local_risks if r['id'] not in recorded]
    if strategy and (strategy['actor'] == 'USER' or strategy['progress']
                     and (strategy['actor'] == 'UNKNOWN' or not strategy['reconciled'])):
        actor = strategy['actor']
        risks.append(dict(id=M4_PLAN, planId=M4_PLAN, source='m4', origin=production['label'], severity='P1',
                          title='本组订单与敞口待核对' if actor == 'SYSTEM' else strategy['nextStep'],
                          observed=production['observedAt'], ack=False, actor=actor,
                          intervention=actor == 'USER', href=strategy['action']['href']))
    risks.sort(key=lambda r: (r['severity'], r['ack'], -(r['observed'] or 0), r['id']))

    def priority(task):
        return {'USER': 0, 'UNKNOWN': 1, 'SYSTEM': 2, 'IDLE': 3}[task['actor']], task['id']

    tasks.sort(key=priority)
    first_local = max(0,LIMIT - len(independent))
    ordered = sorted(tasks[:first_local] + independent, key=priority) + tasks[first_local:]
    sim_risk_plans = {r['id']: r for r in local_risks if r.get('planId')}
    task_by_id = {t['id']: t for t in ordered}
    # A plan and the incident it raised need one owner decision. Keep the action on the original plan.
    attention = {}
    for risk in risks:
        local = sim_risk_plans.get(risk['id'], {})
        if not (risk.get('intervention') or local.get('intervention')):
            continue
        plan_id = risk.get('planId') or local.get('planId')
        item_id = plan_id or 'event:' + risk['id']
        task = task_by_id.get(plan_id)
        attention.setdefault(item_id, dict(id=item_id, source=task['source'] if task else risk['source'],
            title=task['title'] if task else risk['title'], reason=task['nextStep'] if task else risk['title'],
            severity=risk['severity'], action=task['action'] if task else _action('查看事件', risk['href']),
            riskEvidence=dict(source=risk['source'], origin=risk['origin'], observed=risk['observed'], ack=risk['ack'],
                              quality=risk.get('quality'), exposureUsdt=risk.get('exposureUsdt'))))
    for task in ordered:
        if task['actor'] == 'USER':
            attention.setdefault(task['id'], dict(id=task['id'], source=task['source'], title=task['title'],
                reason=task['nextStep'], severity=None, action=task['action']))
    owner_items = list(attention.values())
    sources = dict(terminal=sim, monitoring=monitor, strategies=strategy_source)
    if production is not None:
        sources['m4'] = production
    if live_quality is not None:
        sources['live'] = dict(label='实盘策略',quality=live_quality)
    observed = [s['quality'] in ('AVAILABLE', 'FRESH') if key != 'm4' else s.get('executionQuality') == 'FRESH'
                for key, s in sources.items() if s['quality'] != 'NOT_CONNECTED']
    complete = bool(observed) and all(observed) and all(row['actor'] != 'UNKNOWN' for row in tasks + independent)
    return dict(asOf=_now(now_ms), sources=sources, liveStrategySummary=live_summary,
                tasks=ordered[task_offset:task_offset + LIMIT], totalTasks=len(ordered),
                nextTaskOffset=task_offset + LIMIT if task_offset + LIMIT < len(ordered) else None,
                attentionCount=len(attention) if any(observed) else None, attentionComplete=complete,
                attentionItems=owner_items[attention_offset:attention_offset + LIMIT], attentionOffset=attention_offset,
                previousAttentionOffset=max(0, attention_offset - LIMIT) if attention_offset else None,
                nextAttentionOffset=attention_offset + LIMIT if attention_offset + LIMIT < len(attention) else None,
                recentPlans=recent, risks=risks[:LIMIT], moreRisks=recorded_count > len(recorded_risks) or len(risks) > LIMIT)


def operations_plan(plan_id, terminal=None, *, native_runtime=None, now_ms=None, source_revision=None, live_strategies=None,
                    read_strategy_progress=None):
    is_group = isinstance(plan_id, str) and GROUP.fullmatch(plan_id) is not None
    if is_group and (not isinstance(source_revision, str) or not REVISION.fullmatch(source_revision)):
        raise Problem('按原交易组查询需要传入交易进度中的 source_revision。', 400)
    if source_revision is not None and not is_group:
        raise Problem('来源版本仅用于查询指定的原生交易组。', 400)
    if plan_id == M4_PLAN or is_group:
        if native_runtime is None:
            raise Problem('当前工作区没有此交易计划。', 404)
        try:
            source, task, data = _m4_summary(native_runtime, now_ms, live_strategies,
                                            None if is_group else read_strategy_progress)
            if is_group:
                return group_details(native_runtime, plan_id, source_revision, source, task, receipt_scope(data), now_ms=now_ms)
        except LOCAL_FAILURES:
            raise Problem('本机实盘状态暂时不可用。', 503) from None
        fresh_account = source['accountQuality'] == 'FRESH'
        fills = [dict(venue=_code(str(row.get('venue', '')).upper()), side=_code(row.get('side')),
                      atMs=row.get('atMs') if type(row.get('atMs')) is int else None,
                      quantity=_number(row.get('quantity')), price=_number(row.get('price')))
                 for row in (data.get('recentFills') or [])[:8]]
        ledger = task.get('groupLedger')
        return dict(asOf=_now(now_ms), source=source, plan=task, orders=ledger['orders'] if ledger else None,
                    fills=fills, recordsScope='STRATEGY', ordersScope='ACTIVE_GROUP', fillsScope='STRATEGY',
                    counts=dict(openOrders=data.get('orders') if fresh_account and type(data.get('orders')) is int else None,
                                fills=data.get('fills') if fresh_account and type(data.get('fills')) is int else None))
    if type(plan_id) is not str or not re.fullmatch('[a-z0-9][a-z0-9-]{0,63}', plan_id):
        raise Problem('计划标识无效', 400)
    if terminal is None:
        raise Problem('本机模拟执行未连接', 503)
    try:
        row = terminal.detail(plan_id, reference=False)['plan']
        worker = terminal.health()
        now = _now(now_ms)
        stamp = worker.get('observed_at')
        current = worker.get('status') == 'HEALTHY' and _fresh(stamp, now, 6000)
        task = _local_plan(row, current)
        task['reason'] = row.get('reason')
        task['legs'] = {key: _pick(leg, ('venue', 'product', 'symbol', 'side')) for key, leg in row['legs'].items()}
        task['availableActions'] = row.get('available_actions', []) if current else []
        orders = row['orders']
        fills = row['fills']
        return dict(asOf=now, source=_source('terminal', 'FRESH' if current else 'UNKNOWN', stamp, mode='SIMULATION'),
                    plan=task, recordsScope='PLAN', counts=dict(orders=len(orders), fills=len(fills)),
                    orders=[_pick(order, ('id', 'group', 'leg', 'side', 'state', 'quantity', 'filled_qty', 'limit_price'))
                            for order in orders[-LIMIT:]],
                    fills=[dict(_pick(fill, ('order_id', 'trade_id', 'leg', 'side', 'qty', 'price')),
                                atMs=_ms(fill.get('time'))) for fill in fills[-LIMIT:]])
    except Problem:
        raise
    except LOCAL_FAILURES:
        raise Problem('本机计划记录暂时不可用', 503) from None
