"""Read-only Dashboard projection and bounded monitoring descriptors."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from http.client import HTTPConnection, HTTPException
import json
import re

from experiments.strategy_platform.contracts import PACKAGE_FIELDS, digest_of

from .strategy_catalogue import PLATFORM_FIELDS


CHINA = timezone(timedelta(hours=8))
FIXTURE_SOURCE = '离线演示数据'
REPLAY_SOURCE = '本机 V1 离线回放'
REPLAY_HOST = '127.0.0.1'
REPLAY_PORT = 8797
REPLAY_PATH = '/api/state'
MAX_REPLAY_BYTES = 2_097_152
RESERVED_METRICS = {
    'account', 'accountid', 'accountids', 'actualqty', 'activeinstance', 'activeslots', 'available',
    'actualfeesusdt', 'actualfundingusdt', 'approvedbudgetusdt', 'asof', 'availableusdt', 'balance', 'budget',
    'budgetusdt', 'data', 'datastatus', 'drawdownpct',
    'exposure', 'exposureusdt', 'filledqty', 'groupid', 'id', 'incidents', 'intentid', 'latestevent',
    'grosspnlusdt', 'legaqty', 'legbqty', 'live', 'liveenabled', 'lockedusdt', 'mode', 'order', 'orderid',
    'position', 'positionqty', 'predictedfeesusdt', 'predictedfundingusdt', 'realizednetusdt',
    'reserved', 'reservedusdt', 'risk', 'riskstatus', 'runstatus', 'source', 'status',
    'targetqty', 'unpairedqty', 'unpairedusdt', 'unrealizednetusdt', 'venue', 'version',
}
UNITS = {'', '%', 'bp', 'BTC', 'USDT', '秒', '毫秒', '次', '分', '手'}
WHEN = {'always', 'running', 'position'}
CONNECTORS = tuple({'name': name, 'status': 'NOT_VERIFIED', 'detail': '真实交易所独立验收待完成'}
                   for name in ('Binance', 'Bitget', 'Gate', 'Hyperliquid', 'Aster'))


class ReplayUnavailable(ValueError):
    """The fixed local replay source is absent or did not pass the trust gate."""


def as_iso(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value, CHINA).isoformat(timespec='seconds')
    except (OSError, OverflowError, ValueError):
        return None


def amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, float, int, Decimal)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or abs(number) > Decimal('1e18') or number.as_tuple().exponent < -48:
        return None
    return format(number, 'f')


def total(values):
    numbers = [amount(value) for value in values]
    if not numbers or None in numbers:
        return None
    return format(sum(map(Decimal, numbers)), 'f')


def known_sum(rows, key):
    if any(row.get('dataStatus') not in ('FRESH', None) for row in rows):
        return None
    return total(row.get(key) for row in rows)


def validate_monitoring_schema(raw):
    """A UI extension supplies labels and display rules, never shared facts or executable content."""
    if (type(raw) is not dict or raw.keys() != {'version', 'id', 'definitionId', 'metrics'}
            or type(raw['version']) is not int or raw['version'] != 1):
        raise ValueError('监控描述必须使用 v1 的固定字段')
    ident = re.compile(r'[a-z][a-z0-9_-]{0,47}')
    for key in ('id', 'definitionId'):
        if type(raw[key]) is not str or not ident.fullmatch(raw[key]):
            raise ValueError('监控描述的标识无效')
    if type(raw['metrics']) is not list or not 1 <= len(raw['metrics']) <= 12:
        raise ValueError('监控描述指标数量无效')
    metrics = []
    used = set()
    for row in raw['metrics']:
        if type(row) is not dict or row.keys() != {'id', 'label', 'unit', 'source', 'when', 'missing'}:
            raise ValueError('监控指标必须使用固定字段')
        key = row['id']
        if type(key) is not str or not ident.fullmatch(key):
            raise ValueError('监控指标标识无效')
        canonical = re.sub(r'[_-]', '', key)
        if canonical in RESERVED_METRICS or canonical in used:
            raise ValueError('监控指标不得覆盖公共事实或重复声明')
        if (type(row['unit']) is not str or row['unit'] not in UNITS or type(row['when']) is not str
                or row['when'] not in WHEN or row['source'] != 'strategy.telemetry'):
            raise ValueError('监控指标单位、来源或显示条件不受支持')
        for name in ('label', 'missing'):
            if (type(row[name]) is not str or not 1 <= len(row[name].strip()) <= 48
                    or any(char in row[name] for char in '<>\r\n\t')):
                raise ValueError('监控说明必须是短纯文本')
        used.add(canonical)
        metrics.append(dict(row))
    return dict(raw, metrics=metrics)


def strategy_kind(manifest):
    intents = manifest.get('allowed_intents', ())
    if 'INVENTORY' in intents:
        return 'inventory'
    if 'PAIRED' in intents:
        return 'paired'
    if manifest.get('exposure_class') == 'directional' and 'TARGET' in intents:
        return 'directional'
    return 'custom'


def definition_view(package, *, digest, tests, source, as_of, status='VALIDATED'):
    manifest = package['manifest']
    return dict(id=manifest['strategy_id'], version=manifest['strategy_version'], name=manifest['title'],
                kind=strategy_kind(manifest), status=status, digest=digest, configSchema=manifest['config_schema'],
                risk=package.get('risk', {}), permissions=manifest.get('permissions', []), testResults=tests,
                compatible=True if tests and all(test['status'] == 'PASS' for test in tests) else None,
                source=source, asOf=as_of)


def event_view(key, kind, summary, *, at, source, instance_id=None, group_id=None, order_id=None,
               severity='INFO', details=None):
    return dict(id=key, version=1, dedupeKey=key, type=kind, severity=severity, instanceId=instance_id,
                groupId=group_id, orderId=order_id, at=at, source=source, summary=summary, details=details or {})


def summarize(strategies, accounts, incidents, active):
    summary = {key: known_sum(strategies, key) for key in ('exposureUsdt', 'realizedNetUsdt')}
    summary.update(approvedBudgetUsdt=total(row['budgetUsdt'] for row in strategies),
                   reservedUsdt=total(row['reservedUsdt'] for row in strategies))
    for key in ('actualFeesUsdt', 'predictedFeesUsdt', 'actualFundingUsdt', 'predictedFundingUsdt', 'grossPnlUsdt'):
        summary[key] = (total(strategy['metrics'].get(key) for strategy in strategies)
                        if all(strategy['dataStatus'] == 'FRESH' for strategy in strategies) else None)
    return dict(summary, availableUsdt=known_sum(accounts, 'availableUsdt'),
                running=sum(strategy['runStatus'] == 'RUNNING' for strategy in strategies),
                pending=sum(incident['status'] == 'OPEN' for incident in incidents), activeSlots=int(active is not None))


def account_view(account, as_of, *, data_status='PARTIAL'):
    stamp = as_iso(account.get('reported_at'))
    if not stamp and data_status == 'FRESH':
        data_status = 'PARTIAL'
    fields = {'availableUsdt': 'available_quote', 'reservedUsdt': 'reserved_quote', 'lockedUsdt': 'locked_quote',
              'positionQty': 'net_qty', 'inventoryQty': 'available_base'}
    values = {key: amount(account.get(field)) for key, field in fields.items()}
    # V1 only exposes account quantity and a quote mark. This projection does not call that an authoritative risk fact.
    values['exposureUsdt'] = None
    missing = [key for key, value in values.items() if value is None]
    if data_status in ('STALE', 'RECONCILING', 'UNAVAILABLE'):
        values = dict.fromkeys(values)
        missing = list(values)
    if missing and data_status == 'FRESH':
        data_status = 'PARTIAL'
    return dict(id=account['id'], venue=account.get('venue'), account=account.get('account'),
                instrument=account.get('instrument'), currency='USDT' if str(account.get('instrument')).endswith('/USDT') else None,
                **values, asOf=stamp, snapshotAt=as_of, source=REPLAY_SOURCE, dataStatus=data_status, missingFields=missing)


def _data_status(recovery, market_scenario):
    if recovery:
        return 'RECONCILING'
    if market_scenario in ('stale', 'disconnect', 'mismatch', 'incomparable'):
        return 'STALE'
    return 'FRESH' if market_scenario in ('normal', 'thin', 'unknown', 'partial', 'reverse') else 'UNAVAILABLE'


def _nonzero(value):
    return value is not None and Decimal(value) != 0


def project_order_evidence(orders, fills):
    """Aggregate only uniquely identified and complete fills for the exact order."""
    by_order = {}
    for fill in fills:
        by_order.setdefault(fill.get('orderId'), []).append(fill)
    result = []
    for order in orders:
        rows = by_order.get(order['id'], [])
        unique = {}
        conflict = False
        for row in rows:
            key = row.get('tradeId') or row.get('id')
            if not key or (key in unique and unique[key] != row):
                conflict = True
                break
            unique[key] = row
        average = None
        fees = None
        if unique and not conflict:
            rows = list(unique.values())
            quantities = [amount(row.get('qty')) for row in rows]
            prices = [amount(row.get('price')) for row in rows]
            filled = amount(order.get('filledQty'))
            with localcontext() as ctx:
                ctx.prec = 100
                if (filled is not None and Decimal(filled) > 0 and None not in quantities
                        and all(Decimal(qty) > 0 for qty in quantities) and Decimal(filled) == sum(map(Decimal, quantities))):
                    if None not in prices and all(Decimal(price) > 0 for price in prices):
                        ctx.prec = 34
                        average = amount(sum(Decimal(qty) * Decimal(price) for qty, price in zip(quantities, prices)) / Decimal(filled))
                        ctx.prec = 100
                    by_currency = {}
                    for row in rows:
                        currency, fee = row.get('feeCurrency'), amount(row.get('fee'))
                        if not isinstance(currency, str) or not re.fullmatch(r'[A-Z0-9]{1,12}', currency) or fee is None:
                            break
                        by_currency[currency] = by_currency.get(currency, Decimal(0)) + Decimal(fee)
                    else:
                        fees = [{'currency': currency, 'amount': amount(fee)} for currency, fee in sorted(by_currency.items())]
        result.append(dict(order, averagePrice=average, fees=fees))
    return result


def _replay_rule_values(instance, definition, as_of):
    """Expose persisted instance fields only after their definition identity matches."""
    if not definition or not definition.get('digest') or definition['digest'] != instance.get('definition_digest'):
        return {}, {}
    params = instance.get('params')
    schema = definition.get('configSchema', {}).get('properties', {})
    config = {}
    if isinstance(params, dict) and isinstance(schema, dict):
        for key in PLATFORM_FIELDS.keys() & schema.keys() & params.keys():
            value = params[key]
            if schema[key].get('type') == 'boolean':
                if type(value) is bool:
                    config[key] = value
            elif amount(value) is not None:
                config[key] = amount(value)
    values = {'max_order_usdt': amount(instance.get('max_order_usdt')), 'leverage': amount(instance.get('leverage'))}
    if instance.get('strategy_id') == 'directional-target' and 'allow_reverse' in config:
        values['allow_reverse'] = config['allow_reverse']
    policy = instance.get('inventory_bp_policy')
    policy_fields = {'min_bp', 'max_bp', 'reserve_ratio', 'curve_power'}
    if instance.get('strategy_id') == 'openai-inventory' and isinstance(policy, dict) and policy.keys() == policy_fields:
        observed = {f'InventoryBPPolicy.{key}': amount(policy[key]) for key in sorted(policy_fields)}
        if all(value is not None for value in observed.values()):
            values.update(observed)
    return config, {key: dict(value=value, source='V1 离线实例快照', asOf=as_of, revision=definition['digest'])
                    for key, value in values.items() if value is not None}


def _metrics(instance, kind):
    raw = instance.get('metrics', {})
    values = {key: amount(raw.get(field)) for key, field in (
        ('actualFeesUsdt', 'fees'), ('actualFundingUsdt', 'actual_funding'),
        ('predictedFundingUsdt', 'predicted_funding'), ('grossPnlUsdt', 'realized_pnl'),
    )}
    values.update(predictedFeesUsdt=None, realizedNetUsdt=None, unrealizedNetUsdt=None)
    if kind == 'directional':
        actual, target = amount(raw.get('actual_qty')), amount(raw.get('target_qty'))
        diff = format(Decimal(target) - Decimal(actual), 'f') if actual is not None and target is not None else None
        values.update(actualQty=actual, targetQty=target, deviationQty=diff, drawdownPct=None, signal=None, unit='BTC')
    elif kind == 'paired':
        position = raw.get('position_base') or {}
        coverage = amount(raw.get('exit_coverage'))
        values.update(legAQty=amount(position.get('A')), legBQty=amount(position.get('B')), legAFilledQty=None,
                      legBFilledQty=None, unpairedQty=amount(raw.get('unpaired_qty')), unpairedUsdt=None,
                      spreadBp=amount(raw.get('actual_open_spread_bp')),
                      exitCoveragePct=format(100 * Decimal(coverage), 'f') if coverage is not None else None,
                      reconciledAt=None, unit='BTC')
    elif kind == 'inventory':
        stock = {str(row.get('venue', '')).lower(): amount(row.get('available_base'))
                 for row in raw.get('inventory') or []}
        values.update(bitgetQty=stock.get('bitget'), gateQty=stock.get('gate'), spreadBp=amount(raw.get('spread_bp')),
                      rounds=raw.get('rounds'), inventoryFloor=None, transferable=False, stopReason=instance.get('reason'),
                      recoveryReason=None, unit='份')
    values['telemetry'] = {}
    return values


def _replay_incidents(alerts, strategies, events, orders, as_of, recovery):
    known = {strategy['id']: strategy for strategy in strategies}
    result = []
    for alert in alerts:
        key, code = alert.get('instance_id'), alert.get('code')
        if key not in known or not isinstance(code, str):
            continue
        related = [event for event in events if event['instanceId'] == key]
        outstanding = [order for order in orders if order['instanceId'] == key and order['status'] == 'PENDING']
        order = outstanding[-1] if outstanding else {}
        level = 'CRITICAL' if alert.get('severity') == 'danger' else 'WARNING'
        fact = alert.get('message') or 'V1 未提供异常事实说明'
        stamp = related[-1]['at'] if related else as_of
        ident = f'{key}-{code.lower()}'
        result.append(dict(id=ident, version=1, dedupeKey=ident, severity=level, status='OPEN', instanceId=key,
                           groupId=order.get('groupId'), orderId=order.get('id'),
                           eventIds=[event['id'] for event in related[-4:]], firstAt=None, lastAt=stamp,
                           source=REPLAY_SOURCE, title={'RECOVERY_REQUIRED': '本机回放需要核对', 'UNPAIRED': '双腿尚未配平',
                           'WAITING': '执行等待'}.get(code, '本机异常'),
                           facts=fact, reason='等待对应的原生订单与账户核对' if recovery else '原因以关联 V1 记录为准',
                           systemAction='V1 已阻断新增风险' if recovery else 'V2 仅提供回放事实',
                           residualRisk='仍需核对订单或账户状态' if recovery else '以关联持仓和执行组为准',
                           nextStep='查看关联订单、事件和 V1 对账证据', requiresAck=True, resolutionEventId=None))
    return result


def project_replay(raw):
    if (type(raw) is not dict or raw.get('mode') != 'OFFLINE_REPLAY' or raw.get('live_enabled') is not False
            or raw.get('production_status') != 'NOT READY / LIVE DISABLED'):
        raise ReplayUnavailable('固定本机源没有返回已禁用实盘的离线回放')
    policy = raw.get('policy')
    if (type(policy) is not dict or policy.get('live_enabled') is not False
            or type(policy.get('active_limit')) is not int or policy['active_limit'] != 1
            or policy.get('approved_write_connectors') != [] or policy.get('transfers_enabled') is not False):
        raise ReplayUnavailable('固定本机源的执行限制与 V2 安全契约不符')
    for key in ('instances', 'definitions', 'accounts', 'orders', 'groups', 'fills', 'events', 'alerts', 'reservations'):
        if type(raw.get(key)) is not list or not all(type(row) is dict for row in raw[key]):
            raise ReplayUnavailable('固定本机源的回放结构不完整')
    as_of = as_iso(raw.get('as_of'))
    if as_of is None or type(raw.get('recovery_required')) is not bool:
        raise ReplayUnavailable('固定本机源没有提供可信快照时间或恢复状态')
    recovery, market = raw['recovery_required'], raw.get('market_scenario')
    data_status = _data_status(recovery, market)
    active = raw.get('active_instance')
    instance_ids = [row.get('id') for row in raw['instances']]
    if any(type(key) is not str or not key for key in instance_ids) or len(set(instance_ids)) != len(instance_ids):
        raise ReplayUnavailable('本机回放实例标识缺失或重复')
    running = [row['id'] for row in raw['instances'] if row.get('status') == 'RUNNING']
    if (active is not None and (type(active) is not str or active not in instance_ids)) or len(running) > 1 or (
            running and running[0] != active):
        raise ReplayUnavailable('本机回放的执行名额与运行实例不一致')
    as_of_reconciled = as_iso(raw.get('reconciled_at'))
    defs = []
    for package in raw['definitions']:
        try:
            declared = package.get('digest')
            canonical = {key: package[key] for key in PACKAGE_FIELDS if key in package}
            digest = declared if declared and set(canonical) == set(PACKAGE_FIELDS) and digest_of(canonical) == declared else None
            defs.append(definition_view(package, digest=digest, tests=[], source=REPLAY_SOURCE,
                                        as_of=as_of, status=package.get('status', 'REGISTERED')))
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ReplayUnavailable('固定本机源返回未知策略包格式') from None
    definitions = {(row['id'], row['version']): row for row in defs}
    accounts = [account_view(account, as_of, data_status=data_status) for account in raw['accounts'] if account.get('id')]
    account_index = {row['id']: row for row in accounts}
    events = [event_view(event['id'], event.get('type', 'UNKNOWN'), event.get('reason') or 'V1 审计事件',
                         at=as_iso(event.get('at')), source=REPLAY_SOURCE, instance_id=event.get('instance_id'),
                         group_id=event.get('group_id'), order_id=event.get('order_id'),
                         severity='CRITICAL' if event.get('type') == 'FREEZE' else 'INFO',
                         details={name: event[name] for name in ('actor', 'rule_version', 'version', 'intent_id',
                                  'signal_id', 'fill_id') if name in event})
              for event in raw['events'] if event.get('id')]
    strategies, groups, intents, orders, fills = [], [], [], [], []
    for instance in raw['instances']:
        key, def_id, version = instance.get('id'), instance.get('strategy_id'), instance.get('version')
        if not key:
            continue
        definition = definitions.get((def_id, version))
        kind = definition['kind'] if definition else 'custom'
        config, rule_values = _replay_rule_values(instance, definition, as_of)
        metrics = _metrics(instance, kind)
        position = amount(instance.get('metrics', {}).get('exposure_usdt'))
        reserved = total(row.get('quote') for row in raw['reservations'] if row.get('instance_id') == key)
        if not any(row.get('instance_id') == key for row in raw['reservations']):
            reserved = '0'
        if recovery and active == key:
            risk = 'ORDER_UNKNOWN'
        elif _nonzero(metrics.get('unpairedQty')):
            risk = 'UNPAIRED'
        elif kind == 'inventory' and metrics.get('gateQty') is not None and not _nonzero(metrics['gateQty']):
            risk = 'INVENTORY_SHORT'
        elif _nonzero(position):
            risk = 'EXPOSED'
        else:
            risk = 'CLEAR' if position is not None and data_status == 'FRESH' else 'UNKNOWN'
        linked = [event for event in events if event['instanceId'] == key]
        last_start = next((event['at'] for event in reversed(linked) if event['type'] == 'START'), None)
        if kind == 'directional':
            signals = [event for event in linked if event['type'] == 'SIGNAL']
            if signals:
                metrics.update(signal=signals[-1]['summary'], signalAt=signals[-1]['at'])
        elif kind == 'paired':
            metrics['reconciledAt'] = as_of_reconciled if not recovery else None
        strategies.append(dict(id=key, definitionId=def_id, version=version, name=instance.get('name') or key,
                               kind=kind, runStatus=instance.get('status') or 'UNKNOWN', riskStatus=risk,
                               dataStatus=data_status, asOf=as_of, source=REPLAY_SOURCE,
                               accountIds=instance.get('market_ids') or [], budgetUsdt=amount(instance.get('budget_usdt')),
                               reservedUsdt=reserved, exposureUsdt=position if data_status == 'FRESH' else None,
                               realizedNetUsdt=None, lastEventId=linked[-1]['id'] if linked else None,
                               metrics=metrics, config=config, effectiveRules=rule_values, startedAt=last_start,
                               heartbeatAt=as_iso(instance.get('heartbeat_at')), pauseReason=instance.get('reason'),
                               environment='本机离线回放', deployment='Windows 本机回放',
                               definitionDigest=definition['digest'] if definition and rule_values else None))
    for group in raw['groups']:
        key = group.get('id')
        if not key:
            continue
        source_event = [event['id'] for event in events if event['groupId'] == key]
        stamp = as_iso(group.get('started_at'))
        ids = group.get('order_ids') or []
        intent_id = group.get('intent_id')
        groups.append(dict(id=key, instanceId=group.get('instance_id'), intentId=intent_id, version=group.get('version'),
                           status=group.get('status') or 'UNKNOWN', at=stamp, source=REPLAY_SOURCE,
                           summary=group.get('reason') or '本机回放执行组', orderIds=ids, eventIds=source_event))
        if intent_id:
            intents.append(dict(id=intent_id, instanceId=group.get('instance_id'), groupId=key,
                                version=group.get('version'), signalId=None, at=stamp, source=REPLAY_SOURCE,
                                title='意图引用', reason='V1 快照未提供原始意图正文', status='REFERENCE_ONLY'))
    for order in raw['orders']:
        key = order.get('id')
        if not key:
            continue
        account = account_index.get(order.get('account_id'), {})
        linked = [event for event in events if event['orderId'] == key]
        orders.append(dict(id=key, instanceId=order.get('instance_id'), groupId=order.get('group_id'),
                           version=order.get('version'), venue=account.get('venue'), account=account.get('account'),
                           instrument=account.get('instrument'), side=order.get('side'), status=order.get('status'),
                           quantity=amount(order.get('quantity')), filledQty=amount(order.get('filled_qty')),
                           limitPrice=amount(order.get('limit_price')), venueOrderId=order.get('venue_order_id'),
                           orderType='限价' if amount(order.get('limit_price')) is not None else None,
                           policy=order.get('policy') if order.get('policy') in ('IOC', 'FOK', 'MAKER') else None,
                           leg=order.get('leg') if order.get('leg') in ('A', 'B') else None,
                           at=linked[0]['at'] if linked else None, source=REPLAY_SOURCE,
                           eventIds=[event['id'] for event in linked]))
    seen_fills = {}
    for fill in raw['fills']:
        trade = fill.get('trade_id')
        key = (fill.get('account_id'), trade)
        if not trade:
            continue
        evidence = dict(id=fill.get('id') or f'{key[0]}:{trade}', orderId=fill.get('order_id'), tradeId=trade,
                        qty=amount(fill.get('qty')), price=amount(fill.get('price')), fee=amount(fill.get('fee')),
                        feeCurrency=fill.get('fee_currency'), liquidity=fill.get('liquidity'),
                        at=as_iso(fill.get('time')), source=REPLAY_SOURCE)
        previous = seen_fills.get(key)
        if previous is not None:
            if previous != evidence:
                raise ReplayUnavailable('本机回放的同一成交标识含冲突事实')
            continue
        seen_fills[key] = evidence
        fills.append(evidence)
    incidents = _replay_incidents(raw['alerts'], strategies, events, orders, as_of, recovery)
    health = dict(status='BLOCKED' if recovery else 'DEGRADED' if incidents or data_status != 'FRESH' else 'HEALTHY',
                  liveEnabled=False, readiness='NOT READY', reconciledAt=as_of_reconciled, dataAt=as_of,
                  blockedReason=incidents[0]['facts'] if recovery and incidents else '原订单待核对' if recovery else None,
                  activeLimit=1, activeInstance=active, slotReason='V1 仍有活跃计划或已归属风险' if active else '名额空闲',
                  connectors=list(CONNECTORS))
    return dict(schemaVersion=1, mode='REPLAY', scenario=None, source=REPLAY_SOURCE, asOf=as_of,
                health=health, summary=summarize(strategies, accounts, incidents, active), strategies=strategies,
                definitions=defs, accounts=accounts, incidents=incidents, groups=groups, intents=intents, orders=orders,
                fills=fills, events=events, monitoringSchemas=[])


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ReplayUnavailable('本机回放响应包含重复字段')
    return value


def _reject_constant(_value):
    raise ReplayUnavailable('本机回放响应含无效数值')


def read_replay():
    """Only the existing V1 loopback state endpoint. HTTPConnection never follows redirects or proxies."""
    connection = HTTPConnection(REPLAY_HOST, REPLAY_PORT, timeout=2)
    try:
        connection.request('GET', REPLAY_PATH, headers={'Accept': 'application/json'})
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != 'application/json':
            raise ReplayUnavailable('固定本机回放源没有提供 JSON 状态')
        content = response.read(MAX_REPLAY_BYTES + 1)
        if not 1 <= len(content) <= MAX_REPLAY_BYTES:
            raise ReplayUnavailable('固定本机回放数据量超出预览限制')
        raw = json.loads(content, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        return project_replay(raw)
    except (OSError, HTTPException, UnicodeError, json.JSONDecodeError, KeyError, TypeError, AttributeError):
        raise ReplayUnavailable('本机 V1 回放不可用或响应不符合预览契约') from None
    finally:
        connection.close()
