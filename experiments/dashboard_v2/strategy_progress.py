"""Read-only execution stages for a bound strategy and its current order group."""
import re

from experiments.openai_arbitrage.workspace_binding import EXECUTION_OBSERVATION_MS as M4_EXECUTION_MS

LEASE_EXPIRED = 'WORKSPACE_LEASE_EXPIRED'
RUNNING_STAGES = {'WAITING_SPREAD', 'WAITING_CONDITIONS', 'CHECKING_ENTRY', 'FIRST_SUBMITTED', 'FIRST_WORKING',
                  'FIRST_FILLED', 'HEDGING'}
MARKET_CAUSES = {
    'BITGET_SNAPSHOT_TOO_OLD':'Bitget 最新盘口已过期，正在等待新报价。',
    'BITGET_TIMING_UNVERIFIED':'Bitget 盘口时间尚未通过核验。',
    'BITGET_LOCAL_CLOCK_INCONSISTENT':'本机记录的 Bitget 盘口时间不一致。',
    'BITGET_RESPONSE_OUTSIDE_REQUEST_WINDOW':'Bitget 行情回报超过了本次请求的有效时间。',
    'GATE_WS_DISCONNECTED':'Gate 行情连接中断，后台正在等待盘口恢复。',
    'GATE_SYNCING':'Gate 正在同步盘口。',
    'GATE_SEQUENCE_GAP':'Gate 行情更新不连续，正在重新同步盘口。',
    'LIVE_BOOK_LEASE_EXPIRED':'当前盘口已过期，正在等待新报价。',
    'PRODUCTION_FINAL_BOOK_EXPIRED':'下单前复核时盘口已经过期，正在等待新报价。',
    'LIVE_BOOK_TIMING_UNVERIFIED':'当前盘口的更新时间尚未核实。',
    'PAIR_UNSYNCHRONIZED':'两边盘口的时间尚未对齐。',
    'PUBLIC_MARKET_RATE_LIMITED':'交易所暂时限制了行情请求，后台正在等待重试。',
}
EXECUTION_CAUSES = {
    'VENUE_REQUEST_UNCONFIRMED':'交易所请求的回执未确认，实盘下单已暂停。',
    'ORDER_CHANNEL_STATUS_UNAVAILABLE':'下单通道的最新回报尚未收到。',
    'ORDER_CHANNEL_RECOVERY_REQUIRED':'下单通道已暂停，后台正在核对恢复条件。',
    'PRODUCTION_ACCOUNT_LEDGER_MISMATCH':'交易所账户与本机账本尚未对平。',
    'PRODUCTION_REALIZED_LOSS_PAUSE':'已实现亏损触发了暂停条件。',
    'PRODUCTION_LOSS_LIMIT':'本次风险超过策略允许的亏损额度。',
    'PRODUCTION_STRATEGY_CAPITAL_LIMIT':'本策略的资金占用已达到额度上限。',
    'PRODUCTION_CAPITAL_LIMIT':'本次下单超出已授权的资金额度。',
    'PRODUCTION_WRITE_AUTHORIZATION_EXPIRED':'执行授权已经过期。',
    'PRODUCTION_WRITE_AUTHORIZATION_REVOKED':'执行授权已被撤回。',
    'PRODUCTION_OPEN_ORDERS_REMAIN':'交易所仍有挂单，正在核对原委托。',
    'ORIGINAL_ORDER_UNVERIFIED':'交易所原委托尚未核实。',
    'PRODUCTION_HEDGE_TERMS_REJECTED':'当前补腿条件未通过策略核验。',
    'PRODUCTION_HEDGE_CANCEL_PENDING':'正在等待交易所确认补腿撤单和最终成交。',
    'PRODUCTION_VENUE_PERMISSION_DENIED':'交易所拒绝了当前执行所需的请求，后台已暂停新单。',
    'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED':'交易账户回报已过期，后台正在重新对账。',
    'INSUFFICIENT_AVAILABLE_FUNDS':'当前可用资金不足。',
}

def new_order_status(execution):
    """Describe new entry separately from work on an outstanding pair."""
    p = execution.get('progress') or {}
    stage = p.get('stage')
    reported = execution.get('openingChannel')
    if not stage or stage == 'UNKNOWN' or execution.get('state') == 'UNKNOWN':
        return 'UNKNOWN', '尚未收到这份策略的有效执行回报。'
    waiting = stage in ('WAITING_SPREAD','WAITING_CONDITIONS','CHECKING_ENTRY')
    warning = p.get('fundsWarning')
    reason = p.get('reason') or (warning.get('code') if isinstance(warning,dict) else None)
    reason = reason if isinstance(reason,str) else None
    if reason=='VENUE_REQUEST_UNCONFIRMED' and p.get('checkResumeVenue') and p.get('summary'):
        return 'DISABLED',p['summary']
    if waiting and reported == 'REPORTED_OPEN' and p.get('intent') == 'RUN' and not reason:
        return 'REPORTED_OPEN', None
    if waiting and reported != 'DISABLED':
        return 'UNKNOWN', '执行服务尚未确认新单通道。'
    fixed = {'FIRST_SUBMITTED':'首腿已发送，正在等待交易所回执。', 'FIRST_WORKING':'首腿挂单中。',
             'FIRST_FILLED':'首腿已成交，正在配平。', 'HEDGING':'正在配平当前交易。',
             'PAUSED':'本人已暂停策略。' if p.get('intent')=='PAUSED' else '策略已暂停。',
             'OWNER_PAUSED':'本人已暂停策略。','STOPPED':'策略已停止。','COMPLETED':'本次交易已结束。'}
    why = fixed.get(stage) or execution.get('openingReason') or MARKET_CAUSES.get(reason) or EXECUTION_CAUSES.get(reason)
    if not why and reason == LEASE_EXPIRED:
        why = '本机账户连接超时。'
    if not why and reason and re.fullmatch(r'[A-Z][A-Z0-9_]{1,79}',reason):
        why = (p.get('summary') or '执行服务暂停新单。') + '（' + reason + '）'
    if not why:
        why = ('执行服务已关闭新单通道。' if waiting else p.get('summary') or p.get('label') or '执行服务尚未确认新单通道。')
    blocked = stage in fixed or stage in ('NEEDS_OWNER','GUARDED','WAITING_CONNECTION','WAITING_FUNDS')
    return ('DISABLED' if reported == 'DISABLED' or blocked else 'UNKNOWN'), why


def describe_execution(execution):
    channel, reason = new_order_status(execution)
    execution = dict(execution, openingChannel=channel, openingReason=reason)
    progress = dict(execution.get('progress') or {})
    if progress:
        until = execution.get('validUntilMs')
        cycle = execution.get('runnerObservedAtMs')
        progress['validUntilMs'] = until
        progress.pop('activity',None)
        # A confirmed worker cycle can outlive a quote or order receipt. Only the
        # activity indicator survives that boundary, never quantities or controls.
        if (progress.get('intent')=='RUN' and not execution.get('canCheckResume')
                and type(cycle) is int and type(until) is int and 0<cycle<=until<cycle+M4_EXECUTION_MS):
            activity = None
            if progress.get('stage') in RUNNING_STAGES and not progress.get('reason'):
                waiting = progress['stage'] in ('WAITING_SPREAD','WAITING_CONDITIONS') and not progress.get('group')
                label = '等待价差' if waiting else '正在核对执行进度'
                activity = dict(stage='WAITING_CONDITIONS' if waiting else 'CHECKING_PROGRESS',indicator='running',
                                label=label, displayLabel='运行中 · '+label)
            elif (progress.get('stage') in ('GUARDED','WAITING_CONNECTION','CHECKING_ORDER') and not progress.get('group')
                  and progress.get('summary') and progress.get('reason')):
                activity = dict(stage='CHECKING_PROGRESS',indicator='checking',label='正在复核执行状态',
                                displayLabel='正在复核执行状态',summary='上次核验显示，'+progress['summary'])
            if activity:
                progress['activity'] = dict(activity,observedAtMs=cycle,validUntilMs=cycle+M4_EXECUTION_MS)
        return dict(execution, progress=progress, displayLabel=progress.get('displayLabel') or progress.get('label'),
                    displayReason=progress.get('summary'))
    state = execution.get('state')
    label = {'UNBOUND':'本机执行服务尚未绑定已开启的策略',
             'OTHER_STRATEGY':'本机当前绑定另一份策略'}.get(state, '当前状态待核对')
    return dict(execution, displayLabel=label, displayReason='尚未收到有效的最新执行状态，正在重新读取。' if state == 'UNKNOWN' else None)


def present_progress(progress, intent):
    """Classify one strategy-scoped observation once, before serving any viewer."""
    stage = progress['stage']
    reason = progress.get('reason') if isinstance(progress.get('reason'),str) else None
    if stage=='CHECKING_ORDER' and not progress.get('group') and reason in MARKET_CAUSES:
        stage = 'GUARDED'
    if stage in RUNNING_STAGES:
        indicator = 'running'
    elif stage in ('NEEDS_OWNER', 'GUARDED'):
        indicator = 'attention'
    elif stage in ('STOPPED', 'COMPLETED'):
        indicator = 'stopped'
    elif stage in ('PAUSED', 'OWNER_PAUSED'):
        indicator = 'paused'
    elif stage in ('STARTING','CHECKING_ORDER','CHECKING_ACCOUNT','WAITING_CONNECTION','WAITING_FUNDS'):
        indicator = 'checking'
    else:
        indicator = 'unknown'
    if intent not in ('RUN','PAUSED','STOPPED'):
        intent = 'UNKNOWN'
    actor = progress.get('actor','SYSTEM')
    if stage == 'NEEDS_OWNER':
        actor = 'USER'
    elif indicator in ('paused','stopped'):
        actor = 'IDLE'
    elif indicator == 'unknown':
        actor = 'UNKNOWN'
    result = dict(progress, stage=stage, indicator=indicator, intent=intent, actor=actor)
    if stage == 'WAITING_CONDITIONS':
        result['label'] = '等待价差'
    elif stage == 'FIRST_WORKING':
        result['label'] = '首腿已下单'
    elif stage == 'NEEDS_OWNER':
        result['label'] = '需要你处理'
        if result.get('reason') == LEASE_EXPIRED and not result.get('group'):
            result['summary'] = '本机账户核验超时，实盘下单已暂停。'
    elif stage == 'WAITING_CONNECTION':
        result.update(label='暂缓新开仓', summary='本机账户核验超时，系统正在重试。')
    cause = MARKET_CAUSES.get(reason) or EXECUTION_CAUSES.get(reason)
    if stage=='NEEDS_OWNER' and reason=='VENUE_REQUEST_UNCONFIRMED' and result.get('checkResumeVenue'):
        venue={'bitget':'Bitget','gate':'Gate'}.get(result['checkResumeVenue'], '交易所')
        cause=None
        result['summary']=venue+' 上次读取账户时未取得可确认的回执。实盘已暂停，可在策略详情选择「检测并恢复实盘」。'
    if cause and stage in ('GUARDED','CHECKING_ORDER','CHECKING_ACCOUNT','NEEDS_OWNER'):
        if stage=='NEEDS_OWNER' and result.get('summary') and cause not in result['summary']:
            result['summary'] = cause + result['summary']
        elif stage!='NEEDS_OWNER' or not result.get('summary'):
            result['summary'] = cause
        if stage=='GUARDED' and not result.get('group'):
            result['label'] = '暂停新开仓'
    if stage in ('PAUSED','OWNER_PAUSED') and intent == 'PAUSED':
        result['label'] = '本人已暂停'
    label = result.get('label') or '当前状态待核对'
    result['displayLabel'] = '运行中 · ' + label if indicator == 'running' else label
    result.pop('entryNote',None)
    if (intent in ('PAUSED','STOPPED') and (result.get('group') or {}).get('group')
            and stage not in ('PAUSED','OWNER_PAUSED','STOPPED','COMPLETED')):
        result['entryNote'] = '已暂停新开仓'
    return result


def strategy_binding(operator):
    bound = operator.get('workspaceStrategy')
    if (isinstance(bound, dict) and isinstance(bound.get('id'), str)
            and re.fullmatch('ls-[a-f0-9]{32}', bound['id'])
            and type(bound.get('revision')) is int and 0 < bound['revision'] < 2**31):
        return dict(id=bound['id'], revision=bound['revision'])
    return None


def _stage(data, source, task):
    if source['executionQuality'] != 'FRESH':
        return 'UNKNOWN', '正在核对运行状态', '等待新的执行服务快照。'
    operator = data.get('operator') or {}
    if not data.get('unfinishedPair') and not operator.get('ownerPauseRecorded') and data.get('state') not in ('STOPPED','STARTING'):
        if data.get('durableHalt') == LEASE_EXPIRED:
            return 'NEEDS_OWNER', '需要你处理', '本机账户核验超时，实盘下单已暂停。'
        if (not data.get('durableHalt') and data.get('executionReason') == LEASE_EXPIRED
                and operator.get('preference') == 'RUN'):
            return 'WAITING_CONNECTION', '暂缓新开仓', '本机账户核验超时，系统正在重试。'
    if task['actor'] == 'USER':
        return 'NEEDS_OWNER', '需要你处理', task['nextStep']
    if data.get('state') == 'STOPPED':
        return 'STOPPED', '本机执行服务已停止', None
    if data.get('state') == 'STARTING':
        return 'STARTING', '本机执行服务正在启动', None
    group = task.get('progress')
    if group:
        pending = data['unfinishedPair']
        first = pending.get('firstVenue')
        ledger = task.get('groupLedger') or {}
        orders = ledger.get('orders', [])
        if not first and ledger.get('orderCoverage') == 'ALL_RECORDED' and orders:
            earliest = min(order['createdAtMs'] for order in orders)
            venues = {order['venue'] for order in orders if order['createdAtMs'] == earliest}
            if len(venues) == 1:
                first = venues.pop()
        sent = [order for order in orders if order['dispatchAttempted']]
        if pending.get('state') == 'ORIGINAL_ORDER_UNKNOWN':
            return 'CHECKING_ORDER', '正在核对原单', task['nextStep']
        if data.get('durableHalt') or data.get('executionState') == 'FROZEN':
            return 'GUARDED', '本组执行已暂停', task['nextStep']
        if data.get('executionState') == 'HEDGE_CHECKING':
            return 'CHECKING_ORDER', '正在核对补腿原单', task['nextStep']
        if (data.get('executionState') == 'HEDGE_WORKING'
                or task['actor'] == 'SYSTEM' and (first and any(order['venue'] != first for order in sent)
                    or group['hedged'] is not None and float(group['hedged']) > 0)):
            return 'HEDGING', '正在配平', '后台正在核对补腿委托和两腿成交数量。'
        if (group['firstFilled'] is not None and float(group['firstFilled']) > 0
                or any(order['venue'] == first and order['recordedFillCount'] for order in sent)):
            return 'FIRST_FILLED', '首腿已成交', '后台正在核对补腿条件和回执。'
        if first and any(order['venue'] == first and order['venueOrderLinked'] for order in sent):
            return 'FIRST_SUBMITTED', '首腿已下单', '已关联交易所原单，正在等待成交回报。'
        if sent:
            return 'CHECKING_ORDER', '正在核对原单', '账本已记录发送尝试，正在核对交易所回执。'
        return 'CHECKING_ORDER', '正在核对本组委托', '当前执行组尚无可确认的发送或成交回执。'
    if data.get('durableHalt'):
        return 'GUARDED', '暂停新开仓', '执行保护已暂停开仓，等待后台核对。'
    if operator.get('preference') == 'PAUSED':
        return 'PAUSED', '本人已暂停' if operator.get('ownerPauseRecorded') else '此策略已暂停', None
    if data.get('state') == 'MARKET_FROZEN':
        return 'GUARDED', '等待行情恢复', '两地盘口恢复后，后台会重新核对入场条件。'
    if data.get('executionState') == 'WAITING' and operator.get('preference') == 'RUN' and data['writeEnabled'] and data.get('orderChannel') == 'ARMED':
        if source['accountQuality'] != 'FRESH' or data.get('orders') != 0:
            return 'CHECKING_ACCOUNT', '正在核对账户与挂单', '确认账户和在途委托后更新入场进度。'
        quotes = source['strategyEvidence'].get('inventoryOpportunities') or []
        if any(q['passesDynamicBp'] for q in quotes):
            return 'CHECKING_ENTRY', '正在核对入场条件', '价差估算已达到门槛，执行服务还会核对行情和风控。'
        if quotes:
            reason = '两个方向均未达到入场门槛。' if len(quotes) == 2 else '当前可核对方向的净价差未达到入场门槛。'
            return 'WAITING_SPREAD', '等待价差', '本轮尚未发出首腿。' + reason
        return 'WAITING_CONDITIONS', '等待入场条件', '后台正在监测，这次采样尚无可核对的入场估算。'
    state = data.get('executionState')
    descriptions = {'MARKET_PAUSED':'行情恢复后，后台重新核对入场条件。',
                    'ACCOUNT_PAUSED':'后台正在重新核对账户和执行授权。',
                    'LOSS_PAUSED':'亏损保护已暂停新开仓。', 'FROZEN':'风控已拦截新开仓。'}
    return 'GUARDED', '暂停新开仓', descriptions.get(state, '正在核对本机执行条件。')


def execution_progress(data, source, task, binding):
    stage, label, summary = _stage(data, source, task)
    group = task.get('progress') if stage != 'UNKNOWN' else None
    action = task['action'] if stage == 'NEEDS_OWNER' or group and group.get('group') else None
    quotes = source['strategyEvidence']['inventoryOpportunities'] if stage in ('WAITING_SPREAD','CHECKING_ENTRY') else []
    operator = data.get('operator') or {}
    intent = 'RUN' if operator.get('preference') == 'RUN' else 'PAUSED' if operator.get('ownerPauseRecorded') else 'UNKNOWN'
    actor = {'NEEDS_OWNER':'USER', 'WAITING_CONNECTION':'SYSTEM', 'UNKNOWN':'UNKNOWN'}.get(stage,task['actor'])
    progress = dict(strategyId=binding['id'], strategyRevision=binding['revision'], stage=stage, label=label,
                summary=summary, reason=task['reason'], actor=actor, observedAtMs=source['observedAt'],
                group=group, action=action, directions=quotes)
    return present_progress(progress,intent if stage!='UNKNOWN' else 'UNKNOWN')
