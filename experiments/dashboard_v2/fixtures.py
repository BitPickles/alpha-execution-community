"""Deterministic, offline scenarios. No account, OMS or trading writes."""

from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from experiments.strategy_platform.contracts import digest_of, load_json, run_package_tests, validate_package

from .adapter import CONNECTORS, FIXTURE_SOURCE, definition_view, event_view, summarize, validate_monitoring_schema


SCENARIOS = {'normal', 'unpaired', 'missing', 'stale', 'recovered', 'many', 'empty'}
EXAMPLES = {'directional': 'directional-target', 'paired': 'two-leg-v1', 'inventory': 'openai-inventory',
            'managed_inventory': 'managed-inventory'}
PACKAGE_DIR = Path(__file__).resolve().parents[1] / 'strategy_platform' / 'examples'
AS_OF = '2026-11-08T16:30:00+08:00'
RECOVERED_AT = '2026-11-08T16:34:00+08:00'


def stamp(clock):
    return f'2026-11-08T{clock}+08:00'


@lru_cache(maxsize=len(EXAMPLES))
def sample_package(kind):
    return (PACKAGE_DIR / f'{EXAMPLES[kind]}.json').read_bytes()


def package_report(raw):
    package = validate_package(load_json(raw))
    digest = digest_of(package)
    tests = run_package_tests(package)
    definition = definition_view(package, digest=digest, tests=tests, source='本机 SDK 只读校验',
                                 as_of=None)
    return dict(status='PASS', definition=definition, digest=digest, tests=tests)


@lru_cache(maxsize=1)
def _definitions():
    return [dict(package_report(sample_package(kind))['definition'], source='本机 SDK 示例包', asOf=AS_OF)
            for kind in EXAMPLES]


def _provenance(at=AS_OF):
    return dict(asOf=at, source=FIXTURE_SOURCE)


def _strategy(key, name, *, status, risk, data, accounts, budget, reserved, exposure, metrics, last_event):
    definition = EXAMPLES.get(key, 'monitor-extension')
    return dict(id=key, definitionId=definition, version='1.0.0', name=name, kind=key if key in EXAMPLES else 'custom',
                runStatus=status, riskStatus=risk, dataStatus=data, accountIds=accounts, budgetUsdt=budget,
                reservedUsdt=reserved, exposureUsdt=exposure, realizedNetUsdt=metrics['realizedNetUsdt'],
                lastEventId=last_event, metrics=metrics, config=dict(leverage='1', activeLimit=1, mode='FIXTURE'),
                **_provenance())


def _pnl(gross, fees, funding, net, *, fee_forecast=None, funding_forecast=None, unrealized=None):
    return dict(grossPnlUsdt=gross, actualFeesUsdt=fees, predictedFeesUsdt=fee_forecast, actualFundingUsdt=funding,
                predictedFundingUsdt=funding_forecast, realizedNetUsdt=net, unrealizedNetUsdt=unrealized)


def _account(key, venue, account, instrument, *, available, reserved, locked, exposure, position, inventory):
    return dict(id=key, venue=venue, account=account, instrument=instrument, currency='USDT', availableUsdt=available,
                reservedUsdt=reserved, lockedUsdt=locked, exposureUsdt=exposure, positionQty=position,
                inventoryQty=inventory, dataStatus='FRESH', missingFields=[], **_provenance())


def _event(key, suffix, kind, clock, summary, *, order=None, group=None, severity='INFO', details=None):
    group_id = group or (f'{key}-g1' if key in EXAMPLES else None)
    return event_view(f'{key}-e{suffix}', kind, summary, at=stamp(clock), source=FIXTURE_SOURCE,
                      instance_id=key, group_id=group_id, order_id=order, severity=severity, details=details)


def _incident(key, instance, title, fact, reason, action, risk, next_step, *, severity='CRITICAL',
              group=None, order=None, related=(), at=AS_OF, resolved=None):
    return dict(id=f'incident-{key}', version=1, dedupeKey=f'{instance}/{key}/1', severity=severity,
                status='RESOLVED' if resolved else 'OPEN', instanceId=instance, groupId=group, orderId=order,
                eventIds=list(related), firstAt=at, lastAt=RECOVERED_AT if resolved else at, source=FIXTURE_SOURCE,
                title=title, facts=fact, reason=reason, systemAction=action, residualRisk=risk, nextStep=next_step,
                requiresAck=not resolved, resolutionEventId=resolved)


def _order(key, suffix, venue, account, instrument, side, status, quantity, filled, price, clock, *, group=1):
    leg = {'sim-pair-a': 'A', 'sim-pair-b': 'B'}.get(account)
    return dict(id=f'{key}-o{suffix}', instanceId=key, groupId=f'{key}-g{group}', version='1.0.0',
                venue=venue, account=account, instrument=instrument, side=side, status=status, quantity=quantity,
                filledQty=filled, limitPrice=price, venueOrderId=f'SIM-{key.upper()}-{suffix}', orderType='限价', leg=leg,
                at=stamp(clock), source=FIXTURE_SOURCE, eventIds=[])


def _fill(order, qty, price, fee, clock, *, liquidity='MAKER'):
    key = order['id']
    return dict(id=f'fill-{key}', orderId=key, tradeId=f'SIM-TRADE-{key.upper()}', qty=qty, price=price, fee=fee,
                feeCurrency='USDT', liquidity=liquidity, at=stamp(clock), source=FIXTURE_SOURCE)


def _group(key, suffix, status, clock, title, reason, signal):
    key_id = f'{key}-g{suffix}'
    intent_id = f'{key}-i{suffix}'
    common = dict(instanceId=key, version='1.0.0', at=stamp(clock), source=FIXTURE_SOURCE)
    group = dict(id=key_id, intentId=intent_id, status=status, summary=title, orderIds=[], eventIds=[], **common)
    intent = dict(id=intent_id, groupId=key_id, signalId=signal, title=title, reason=reason, status=status, **common)
    return group, intent


def _fixture_rows(scenario):
    normal = scenario == 'normal'
    recovered = scenario == 'recovered'
    paused = not normal
    paired_long = '0' if normal else '0.00082'
    paired_short = '0' if normal else '-0.00082' if recovered else '-0.00058'
    unpaired = '0.00024' if not normal and not recovered else '0'
    directional_qty = '0.003' if normal else '0'
    rows = [
        _strategy('directional', 'BTC 动量目标仓位', status='RUNNING' if normal else 'STOPPED',
                  risk='EXPOSED' if normal else 'CLEAR', data='FRESH', accounts=['acct-directional'],
                  budget='600', reserved='20' if normal else '0', exposure='150' if normal else '0',
                  metrics=dict(actualQty=directional_qty, targetQty='0.004', deviationQty='0.001' if normal else '0.004',
                               drawdownPct='2.8', signal='BTC 动量信号：目标净多 0.004 BTC',
                               signalAt=stamp('16:05:00'), unit='BTC',
                               **_pnl('8.43', '0.48', '0.15', '8.10', fee_forecast='0.20',
                                      funding_forecast='0.30', unrealized='0.83' if normal else '0')),
                  last_event='directional-e2' if normal else 'directional-e4'),
        _strategy('paired', 'BTC 现货 / 永续配平', status='PAUSED' if paused else 'STOPPED',
                  risk='MATCHED' if recovered else 'CLEAR' if normal else 'UNPAIRED',
                  data='FRESH' if normal or recovered else 'RECONCILING', accounts=['acct-pair-a', 'acct-pair-b'],
                  budget='400', reserved='120' if paused else '0', exposure='82.00' if recovered else '70.00' if paused else '0',
                  metrics=dict(legAQty=paired_long, legBQty=paired_short,
                               legAFilledQty='0.00082', legBFilledQty='0.00082' if recovered or normal else '0.00058',
                               unpairedQty=unpaired, unpairedUsdt='12.00' if unpaired != '0' else '0',
                               spreadBp='96.2', exitCoveragePct='70' if recovered else '100' if normal else None,
                               reconciledAt=RECOVERED_AT if recovered else stamp('16:07:00') if normal else stamp('16:12:00'),
                               unit='BTC',
                               **_pnl('2.58', '0.16', '0.09' if normal or recovered else None,
                                      '2.51' if normal or recovered else None, fee_forecast='0.12',
                                      funding_forecast='0.08', unrealized='0.38' if recovered else '0' if normal else None)),
                  last_event='paired-e9' if recovered else 'paired-e7' if paused else 'paired-e10'),
        _strategy('inventory', 'OpenAI 盘前独立库存价差', status='STOPPED',
                  risk='CLEAR' if normal or recovered else 'INVENTORY_SHORT', data='FRESH',
                  accounts=['acct-inv-bg', 'acct-inv-gate'], budget='380', reserved='0', exposure='0',
                  metrics=dict(bitgetQty='1.50' if normal or recovered else '2.50', gateQty='1.00' if normal or recovered else '0',
                               spreadBp='112.8', rounds=3, inventoryFloor='0.50', transferable=False, unit='份',
                               stopReason='已按演示操作员决定结束本轮' if normal or recovered else 'Gate 可卖库存耗尽，停止创建新执行组',
                               recoveryReason=('已独立确认，并以两地分别限价的回补记录恢复可卖库存' if recovered
                                               else '等待独立确认两地反向限价回补，严禁跨所划转'),
                               **_pnl('2.75' if recovered else '2.10', '0.52' if recovered else '0.48', '0',
                                      '2.23' if recovered else '1.62', fee_forecast='0.22',
                                      funding_forecast='0', unrealized='0')),
                  last_event='inventory-e6' if recovered else 'inventory-e3' if paused else 'inventory-e2'),
    ]
    accounts = [
        _account('acct-directional', 'Synthetic', 'sim-directional', 'BTC/USDT',
                 available='800.00', reserved='20' if normal else '0', locked='150' if normal else '0',
                 exposure='150' if normal else '0', position=directional_qty, inventory=None),
        _account('acct-pair-a', 'Binance', 'sim-pair-a', 'BTC/USDT',
                 available='290.00', reserved='75' if paused else '0', locked='41' if paused else '0',
                 exposure='41' if paused else '0', position=paired_long, inventory=paired_long),
        _account('acct-pair-b', 'Bitget', 'sim-pair-b', 'BTC/USDT',
                 available='320.00', reserved='45' if paused else '0', locked='29' if paused else '0',
                 exposure='41' if recovered else '29' if paused else '0', position=paired_short, inventory=None),
        _account('acct-inv-bg', 'Bitget', 'sim-inventory-bg', 'OPENAI-BG/USDT',
                 available='122.10', reserved='0', locked='0', exposure='0', position='0',
                 inventory=rows[2]['metrics']['bitgetQty']),
        _account('acct-inv-gate', 'Gate', 'sim-inventory-gate', 'OPENAI-GATE/USDT',
                 available='171.68', reserved='0', locked='0', exposure='0', position='0',
                 inventory=rows[2]['metrics']['gateQty']),
    ]
    if paused and not recovered:
        rows[1]['riskFlags'] = ['ORDER_UNKNOWN', 'UNPAIRED']
        for account in accounts[1:3]:
            account.update(dataStatus='RECONCILING', availableUsdt=None, asOf=stamp('16:12:00'),
                           missingFields=['availableUsdt'])
    return rows, accounts


def _execution(scenario):
    normal = scenario == 'normal'
    recovered = scenario == 'recovered'
    pairs = [
        _group('directional', 1, 'COMPLETED', '16:06:00', '主动仓位限价调整',
               '目标差额通过模拟限价和可用余额预检', 'directional-s1'),
        _group('paired', 1, 'COMPLETED' if normal or recovered else 'RECONCILING', '16:15:00',
               'BTC 两腿开仓配平', '实际成交数量作为第二腿配平依据', 'paired-s1'),
        _group('inventory', 1, 'COMPLETED', '16:10:00', 'OpenAI 两地独立库存价差 · 第 3 轮',
               '分别使用 Bitget 可买额度和 Gate 可卖库存', 'inventory-s3'),
    ]
    direction = _order('directional', 1, 'Synthetic', 'sim-directional', 'BTC/USDT', 'BUY', 'FILLED',
                       '0.003', '0.003', '50000', '16:06:00')
    first = _order('paired', 1, 'Binance', 'sim-pair-a', 'BTC/USDT', 'BUY',
                   'CANCELED' if normal or recovered else 'CANCEL_UNKNOWN', '0.0012', '0.00082', '50000', '16:15:00')
    second = _order('paired', 2, 'Bitget', 'sim-pair-b', 'BTC/USDT', 'SELL', 'FILLED',
                    '0.00082' if normal else '0.00058', '0.00082' if normal else '0.00058', '50100', '16:15:30')
    bitget = _order('inventory', 1, 'Bitget', 'sim-inventory-bg', 'OPENAI-BG/USDT', 'BUY', 'FILLED',
                    '1', '1', '20.00', '16:10:00')
    gate = _order('inventory', 2, 'Gate', 'sim-inventory-gate', 'OPENAI-GATE/USDT', 'SELL', 'FILLED',
                  '1', '1', '20.70', '16:10:01')
    orders = [direction, first, second, bitget, gate]
    fills = [
        _fill(direction, '0.003', '50000', '0.07', '16:06:01'),
        _fill(first, '0.00082', '50000', '0.02', '16:15:01'),
        _fill(second, second['filledQty'], '50100', '0.02', '16:15:31'),
        _fill(bitget, '1', '20.00', '0.08', '16:10:01'),
        _fill(gate, '1', '20.70', '0.08', '16:10:02'),
    ]
    events = [
        _event('directional', 1, 'SIGNAL', '16:05:00', 'BTC 动量信号将目标调整为净多 0.004 BTC',
               details={'targetQty': '0.004', 'unit': 'BTC'}),
        _event('directional', 2, 'FILL', '16:06:01', '限价买入成交 0.003 BTC', order=direction['id']),
        _event('paired', 1, 'ORDER_SENT', '16:15:00', '首腿限价单进入本机演示回放', order=first['id']),
        _event('paired', 2, 'PARTIAL_FILL', '16:15:01', '首腿实际成交 0.00082 / 0.0012 BTC', order=first['id'],
               details={'qty': '0.00082', 'tradeId': fills[1]['tradeId']}),
        _event('paired', 3, 'FILL', '16:15:31', f"第二腿实际成交 {second['filledQty']} BTC", order=second['id']),
        _event('inventory', 1, 'FILL', '16:10:01', 'Bitget 独立账户买入 1 份', order=bitget['id']),
        _event('inventory', 2, 'FILL', '16:10:02', 'Gate 独立账户卖出 1 份', order=gate['id']),
    ]
    for number, group_number, minute, buy_id in ((1, 3, '02', 5), (2, 4, '07', 7)):
        clock = f'16:{minute}:00'
        pairs.append(_group('inventory', group_number, 'COMPLETED', clock, f'OpenAI 两地独立库存价差 · 第 {number} 轮',
                            '分别预留本所可买额度和可卖库存', f'inventory-s{number}'))
        for suffix, venue, account, instrument, side, price in (
                (buy_id, 'Bitget', 'sim-inventory-bg', 'OPENAI-BG/USDT', 'BUY', '20.00'),
                (buy_id + 1, 'Gate', 'sim-inventory-gate', 'OPENAI-GATE/USDT', 'SELL', '20.70')):
            entry = _order('inventory', suffix, venue, account, instrument, side, 'FILLED', '1', '1',
                           price, clock, group=group_number)
            orders.append(entry)
            fills.append(_fill(entry, '1', price, '0.08', f'16:{minute}:01'))
            events.append(_event('inventory', 10 + suffix, 'FILL', f'16:{minute}:01', f'{venue} 第 {number} 轮独立成交 1 份',
                                 order=entry['id'], group=entry['groupId']))
    if normal:
        pairs.append(_group('paired', 2, 'COMPLETED', '16:22:00', 'BTC 两腿确认平仓', '模拟退出已独立批准', 'paired-s2'))
        for suffix, venue, account, side, price in (
                (3, 'Binance', 'sim-pair-a', 'SELL', '50020'), (4, 'Bitget', 'sim-pair-b', 'BUY', '50080')):
            close = _order('paired', suffix, venue, account, 'BTC/USDT', side, 'FILLED', '0.00082', '0.00082',
                           price, '16:22:00', group=2)
            orders.append(close)
            fills.append(_fill(close, '0.00082', price, '0.02', '16:22:01'))
        events.extend([
            _event('paired', 5, 'CANCEL_CONFIRMED', '16:16:00', '首腿剩余撤单已确认', order=first['id']),
            _event('paired', 10, 'RISK_CLEARED', '16:23:00', '双腿平仓后归零且已完成核对', group='paired-g2',
                   details={'reconciled': True, 'legAQty': '0', 'legBQty': '0'}),
        ])
    else:
        pairs.append(_group('directional', 2, 'COMPLETED', '16:12:00', '主动仓位按独立限价归零',
                            '原先的离线调仓计划已退出', 'directional-s2'))
        closed = _order('directional', 2, 'Synthetic', 'sim-directional', 'BTC/USDT', 'SELL', 'FILLED',
                        '0.003', '0.003', '50100', '16:12:00', group=2)
        orders.append(closed)
        fills.append(_fill(closed, '0.003', '50100', '0.07', '16:12:01'))
        events.extend([
            _event('directional', 4, 'POSITION_FLAT', '16:12:01', '确认归零 0 BTC，保留调仓历史',
                   order=closed['id'], group='directional-g2'),
            _event('paired', 5, 'CANCEL_UNKNOWN', '16:16:00', '撤单结果未知，冻结新增风险',
                   order=first['id'], severity='CRITICAL'),
            _event('paired', 6, 'DUPLICATE_IGNORED', '16:17:00', '相同成交回报重复到达，未重新计入成交',
                   order=first['id'], details={'originalTradeId': fills[1]['tradeId'], 'countedAgain': False}),
            _event('paired', 7, 'RISK_PAUSED', '16:18:00', '尚有 0.00024 BTC 未配平，名额被恢复流程占用',
                   order=first['id'], severity='WARNING'),
            _event('inventory', 3, 'INVENTORY_EXHAUSTED', '16:20:00', 'Gate 可卖库存为 0，停止创建新组',
                   order=gate['id'], severity='WARNING'),
        ])
    if recovered:
        hedge = _order('paired', 3, 'Bitget', 'sim-pair-b', 'BTC/USDT', 'SELL', 'FILLED',
                       '0.00024', '0.00024', '50080', '16:33:00')
        orders.append(hedge)
        fills.append(_fill(hedge, '0.00024', '50080', '0.01', '16:33:01'))
        pairs.append(_group('inventory', 2, 'COMPLETED', '16:33:00', '两地独立限价反向回补',
                            '演示操作员单独确认两地分别回补，不划转资产', 'inventory-s4'))
        for suffix, venue, account, instrument, side, price in (
                (3, 'Bitget', 'sim-inventory-bg', 'OPENAI-BG/USDT', 'SELL', '20.70'),
                (4, 'Gate', 'sim-inventory-gate', 'OPENAI-GATE/USDT', 'BUY', '20.05')):
            reverse = _order('inventory', suffix, venue, account, instrument, side, 'FILLED', '1', '1', price,
                             '16:33:00', group=2)
            orders.append(reverse)
            fills.append(_fill(reverse, '1', price, '0.02', '16:33:02'))
        events.extend([
            _event('paired', 8, 'PROCESS_RESTARTED', '16:32:00', '重启恢复原订单 ID，读取原生事件快照',
                   order=first['id'], details={'sameVenueOrderId': first['venueOrderId']}),
            _event('paired', 11, 'FILL', '16:33:01', '剩余 0.00024 BTC 完成受限配平', order=hedge['id']),
            _event('paired', 9, 'RECOVERY_RECONCILED', '16:34:00', '原撤单结果、两腿成交及仓位已完成离线核对',
                   order=first['id'], details={'reconciled': True, 'unpairedQty': '0', 'sameVenueOrderId': first['venueOrderId'],
                                              'orderIds': [first['id'], second['id'], hedge['id']]}),
            _event('inventory', 5, 'INVENTORY_REBALANCED', '16:33:02', '两地独立限价回补完成',
                   order='inventory-o4', group='inventory-g2', details={'crossVenueTransfer': False}),
            _event('inventory', 6, 'RECOVERY_RECONCILED', '16:34:00', 'Gate 1.00 份可卖库存核对完成',
                   order='inventory-o2', group='inventory-g1',
                   details={'reconciled': True, 'gateQty': '1.00', 'recoveryGroupId': 'inventory-g2'}),
        ])
    events.sort(key=lambda event: event['at'])
    groups, intents = map(list, zip(*pairs, strict=True))
    for row in groups:
        row.update(orderIds=[order['id'] for order in orders if order['groupId'] == row['id']],
                   eventIds=[event['id'] for event in events if event['groupId'] == row['id']])
    for row in orders:
        row['eventIds'] = [event['id'] for event in events if event['orderId'] == row['id']]
    return groups, intents, orders, fills, events


def _incidents(scenario):
    if scenario == 'normal':
        return []
    recovered = scenario == 'recovered'
    return [
        _incident('cancel', 'paired', '撤单结果未知', 'Binance 模拟账户首腿尚未收到撤单最终回报。',
                  '本机回放中的撤单响应中断，剩余委托状态需以原订单核对。', '冻结新增风险并保持原订单引用。',
                  '已通过原委托核对证据解除。' if recovered else '订单可能仍未终止，已有成交不回滚。',
                  '打开原订单与重启核对证据。', group='paired-g1', order='paired-o1',
                  related=('paired-e5', 'paired-e6', 'paired-e8', 'paired-e9') if recovered else ('paired-e5', 'paired-e6'),
                  at=stamp('16:16:00'), resolved='paired-e9' if recovered else None),
        _incident('unpaired', 'paired', '双腿尚未配平', 'Binance 实际成交 0.00082 BTC，Bitget 已成交 0.00058 BTC。待配平 0.00024 BTC。',
                  '首腿部分成交，次腿仅按已确认实际量配平。', '暂停创建新组，保留原组和恢复名额。',
                  '当前未配平已由同一组证据归零。' if recovered else '剩余 0.00024 BTC，模拟名义约 12.00 USDT。',
                  '先检查两腿订单和核对证据。', group='paired-g1', order='paired-o2',
                  related=('paired-e2', 'paired-e3', 'paired-e7', 'paired-e9') if recovered else ('paired-e2', 'paired-e3', 'paired-e7'),
                  at=stamp('16:18:00'), resolved='paired-e9' if recovered else None),
        _incident('inventory', 'inventory', 'Gate 可卖库存耗尽', 'Gate OPENAI-GATE 模拟可卖库存为 0 份，Bitget 库存独立。',
                  '已完成 3 轮，Gate 库存低于 0.50 份限制。', '停止新增价差交易，保留两地历史与库存。',
                  '当前库存已恢复至 1.00 份，策略仍停止。' if recovered else '仍有库存限制，两个市场不可互转。',
                  '查看独立限价回补记录。' if recovered else '检查两地库存并查看需要单独确认的反向回补方案。',
                  severity='WARNING', group='inventory-g1', order='inventory-o2',
                  related=('inventory-e3', 'inventory-e5', 'inventory-e6') if recovered else ('inventory-e3',),
                  at=stamp('16:20:00'), resolved='inventory-e6' if recovered else None),
    ]


def _degrade(scenario, strategies, accounts, incidents, events):
    data = 'STALE' if scenario == 'stale' else 'PARTIAL'
    stamp_at = stamp('16:01:00') if data == 'STALE' else stamp('16:26:00')
    reason = '行情与账户回放已过时' if data == 'STALE' else '缺少账户可用资金与资金费核对快照'
    account = accounts[0]
    account.update(dataStatus=data, asOf=stamp_at, availableUsdt=None, exposureUsdt=None,
                   missingFields=['availableUsdt', 'exposureUsdt'])
    strategy = strategies[0]
    strategy.update(dataStatus=data, riskStatus='UNKNOWN', asOf=stamp_at, realizedNetUsdt=None, exposureUsdt=None)
    strategy['metrics'].update(actualQty=None, actualFundingUsdt=None, realizedNetUsdt=None, unrealizedNetUsdt=None)
    strategy['lastEventId'] = 'directional-e10'
    events.append(_event('directional', 10, 'DATA_STALE' if data == 'STALE' else 'DATA_MISSING', '16:26:00',
                         reason, severity='WARNING', details={'missingFields': account['missingFields']}))
    incidents.append(_incident('data', 'directional', reason, reason, '本机演示快照的字段缺失或延迟。',
                               '拒绝将受影响指标加入汇总。', '不能确认受影响账户余额与收益。',
                               '查看字段时间、来源和资金核对证据。', severity='WARNING',
                               related=('directional-e10',), at=stamp('16:26:00')))


def _extend(strategies, definitions, incidents, events):
    package = load_json(sample_package('directional'))
    package['manifest'].update(strategy_id='monitor-extension', exposure_class='other', title='盘口观察扩展')
    telemetry = package['manifest']['telemetry_schema']
    telemetry['properties'] = {'liquidity_score': {'type': 'decimal', 'description': '盘口稳定度'}}
    package['dashboard']['summary_metric'] = 'liquidity_score'
    package = validate_package(package)
    definitions.append(definition_view(package, digest=digest_of(package), tests=run_package_tests(package),
                                       source='本机 SDK 扩展示例', as_of=AS_OF))
    schema = validate_monitoring_schema(dict(version=1, id='book-observer-v1', definitionId='monitor-extension',
        metrics=[dict(id='liquidity_score', label='盘口稳定度', unit='分', source='strategy.telemetry',
                      when='always', missing='暂无策略遥测')]))
    strategies.append(_strategy('extension', '盘口观察扩展', status='DISABLED', risk='CLEAR', data='FRESH',
                                accounts=[], budget='0', reserved='0', exposure='0',
                                metrics=dict(telemetry={'liquidity_score': '82.6'},
                                             **_pnl(None, None, None, None)), last_event=None))
    for index in range(1, 37):
        key = f'observer-{index:02}'
        anomaly = index in (6, 18, 31)
        template = _strategy(key, f'模拟观察策略 {index:02}', status='PAUSED' if anomaly else 'DISABLED',
                             risk='UNKNOWN' if anomaly else 'CLEAR', data='PARTIAL' if anomaly else 'FRESH',
                             accounts=[], budget='0', reserved='0', exposure=None if anomaly else '0',
                             metrics=dict(telemetry={'liquidity_score': None if anomaly else str(70 + index / 10)},
                                          **_pnl(None, None, None, None)),
                             last_event=f'{key}-e1' if anomaly else None)
        strategies.append(template)
        if anomaly:
            events.append(_event(key, 1, 'DATA_MISSING', '16:27:00', '监控指标缺少最近来源快照', severity='WARNING'))
            incidents.append(_incident(key, key, f'观察策略 {index:02} 数据缺失', '策略遥测不可用。',
                                       '缺少最近盘口快照。', '保持暂停，忽略不可信读数。',
                                       '不能验证策略最新指标。', '查看账户和监控来源。',
                                       severity='WARNING', related=(f'{key}-e1',), at=stamp('16:27:00')))
    return [schema]


def fixture_snapshot(scenario='unpaired'):
    if scenario not in SCENARIOS:
        raise ValueError('未识别的离线演示场景')
    definitions = deepcopy(_definitions())
    schemas = []
    if scenario == 'empty':
        strategies, accounts, groups, intents, orders, fills, events, incidents = ([] for _ in range(8))
    else:
        strategies, accounts = _fixture_rows(scenario)
        groups, intents, orders, fills, events = _execution(scenario)
        incidents = _incidents(scenario)
        if scenario in ('missing', 'stale'):
            _degrade(scenario, strategies, accounts, incidents, events)
        if scenario == 'many':
            schemas = _extend(strategies, definitions, incidents, events)
    active = None if scenario == 'empty' else 'directional' if scenario == 'normal' else 'paired'
    unresolved = [item for item in incidents if item['status'] == 'OPEN']
    as_of = stamp('16:35:00') if scenario == 'recovered' else AS_OF
    if scenario == 'recovered':
        for row in strategies + accounts:
            row['asOf'] = as_of
    health = dict(status='BLOCKED' if unresolved else 'HEALTHY', liveEnabled=False, readiness='NOT READY',
                  reconciledAt=RECOVERED_AT if scenario == 'recovered' else None if scenario == 'empty' else stamp('16:12:00'),
                  dataAt=stamp('16:01:00') if scenario == 'stale' else as_of,
                  blockedReason=unresolved[0]['systemAction'] if unresolved else None, activeLimit=1, activeInstance=active,
                  slotReason={'directional': '主动策略运行占用', 'paired': '已暂停，原双腿仍有持仓或需恢复'}.get(active, '名额空闲'),
                  connectors=list(CONNECTORS))
    return dict(schemaVersion=1, mode='FIXTURE', scenario=scenario, source=FIXTURE_SOURCE, asOf=as_of,
                health=health, summary=summarize(strategies, accounts, incidents, active), strategies=strategies,
                definitions=definitions, accounts=accounts, incidents=incidents, groups=groups, intents=intents,
                orders=orders, fills=fills, events=events, monitoringSchemas=schemas)
