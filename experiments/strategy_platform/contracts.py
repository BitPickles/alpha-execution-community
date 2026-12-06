"""Versioned JSON contracts for offline Agent proposals."""

from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
import math
import re
from typing import TypedDict
from unicodedata import category

from experiments.two_leg.model import parse_plan


SCHEMA_VERSION = 1
MAX_PAYLOAD_BYTES = 65_536
MAX_TTL = 300
PACKAGE_FIELDS = ('manifest', 'signal_logic', 'risk', 'dashboard', 'tests', 'documentation')
KINDS = {
    'target_position': frozenset({'TARGET'}),
    'paired_legs': frozenset({'PAIRED', 'INVENTORY'}),
    'multi_leg': frozenset({'MULTI_LEG'}),
}
EXPOSURES = {'directional', 'market_neutral', 'relative_value', 'inventory_spread', 'other'}
MARKET_DATA = {'book', 'account', 'funding', 'position', 'inventory', 'fee_schedule'}
VENUES = {'synthetic', 'binance', 'bitget', 'gate', 'hyperliquid', 'aster'}
PRODUCTS = {'SPOT', 'PERP'}
MAX_VALUE = Decimal('1000000000')


class ContractError(ValueError):
    """An input cannot be admitted to the offline protocol."""


class StrategyDefinition(TypedDict):
    manifest: dict
    signal_logic: dict
    risk: dict
    dashboard: dict
    tests: list[dict]
    documentation: dict
    digest: str
    status: str


class VersionBinding(TypedDict):
    version: str
    definition_digest: str
    params: dict[str, str | int | bool]
    budget_usdt: str


class StrategyInstance(VersionBinding):
    id: str
    strategy_id: str
    name: str
    status: str
    version_history: list[VersionBinding]


class Signal(TypedDict):
    id: str
    instance_id: str
    strategy_version: str
    snapshot_id: str
    source: str
    observed_at: int | float
    expires_at: int | float


class TradeIntent(TypedDict):
    id: str
    idempotency_key: str
    instance_id: str
    strategy_version: str
    snapshot_id: str
    signal_id: str
    observed_at: int | float
    expires_at: int | float
    kind: str
    target: dict


def _pairs(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ContractError('JSON 含有重复字段')
        values[key] = value
    return values


def _invalid_constant(_name):
    raise ContractError('JSON 只接受有限数值')


def load_json(raw):
    """Read a single bounded UTF-8 JSON document and reject ambiguous keys."""
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_PAYLOAD_BYTES:
        raise ContractError('JSON 文档大小须在 1 至 65536 字节')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_invalid_constant)
        canonical_json(value)
        return value
    except ContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ContractError('无效的 UTF-8 JSON 文档') from exc


def canonical_json(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ContractError('文档包含无法编码的 JSON 值') from exc
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise ContractError('JSON 文档超过 65536 字节')
    return encoded


def digest_of(value):
    return sha256(canonical_json(value)).hexdigest()


def check_definition(definition):
    try:
        body = {key: definition[key] for key in PACKAGE_FIELDS}
        if digest_of(body) == definition['digest']:
            return
    except (KeyError, TypeError) as exc:
        raise ContractError('策略版本缺少固定摘要') from exc
    raise ContractError('固定策略版本的内容与摘要不符')


def fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ContractError('字段缺失或含有未声明字段')


def text(value, field, *, maximum=500):
    if (type(value) is not str or not 1 <= len(value.strip()) <= maximum or
            any(category(char) in ('Cc', 'Cf', 'Cs') for char in value)):
        raise ContractError(f'{field} 必须是有长度限制的文本')
    return value.strip()


def identifier(value, field):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value):
        raise ContractError(f'{field} 标识符无效')
    return value


def strategy_identifier(value):
    if type(value) is not str or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', value):
        raise ContractError('strategy_id 须为小写字母、数字和连字符')
    return value


def version_identifier(value):
    if type(value) is not str or not re.fullmatch(r'(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){2}', value):
        raise ContractError('策略版本须采用 major.minor.patch')
    return value


def choice(value, options, field):
    if type(value) is not str or value not in options:
        raise ContractError(f'{field} 不在允许的枚举值中')
    return value


def boolean(value, field):
    if type(value) is not bool:
        raise ContractError(f'{field} 须为布尔值')
    return value


def integer(value, field, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ContractError(f'{field} 须为有效整数')
    return value


def decimal_text(value, field, *, low=-MAX_VALUE, high=MAX_VALUE):
    if type(value) is int and abs(value) <= MAX_VALUE:
        value = str(value)
    if (type(value) is not str or len(value) > 32 or
            not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', value)):
        raise ContractError(f'{field} 须使用十进制字符串或整数')
    number = Decimal(value)
    if not low <= number <= high:
        raise ContractError(f'{field} 超出允许范围')
    normal = format(number, 'f')
    return '0' if number == 0 else normal.rstrip('0').rstrip('.') if '.' in normal else normal


def positive_decimal(value, field, *, high=MAX_VALUE):
    normalized = decimal_text(value, field, low=Decimal(0), high=high)
    if normalized == '0':
        raise ContractError(f'{field} 须大于零')
    return normalized


def _names(value, options, field):
    if type(value) is not list or len(value) > len(options):
        raise ContractError(f'{field} 列表无效')
    names = [choice(item, options, field) for item in value]
    if len(names) != len(set(names)):
        raise ContractError(f'{field} 含重复值')
    return names


def normalize_market(raw):
    fields(raw, ('venue', 'account', 'instrument', 'product'))
    symbol = raw['instrument']
    if type(symbol) is not str or not re.fullmatch(r'[A-Z0-9][A-Z0-9-]{1,23}/[A-Z0-9]{2,12}', symbol):
        raise ContractError('instrument 须使用 BASE/QUOTE 格式')
    base, quote = symbol.split('/')
    if base == quote:
        raise ContractError('标的与计价币不能相同')
    return dict(venue=choice(raw['venue'], VENUES, 'venue'), account=identifier(raw['account'], 'account'),
                instrument=symbol, product=choice(raw['product'], PRODUCTS, 'product'))


def _property_value(value, name, schema):
    kind = schema['type']
    if kind == 'decimal':
        return decimal_text(value, name, low=Decimal(schema.get('minimum', -MAX_VALUE)),
                            high=Decimal(schema.get('maximum', MAX_VALUE)))
    if kind == 'integer':
        return integer(value, name, schema.get('minimum', -10**9), schema.get('maximum', 10**9))
    if kind == 'boolean':
        return boolean(value, name)
    result = text(value, name, maximum=100)
    if 'enum' in schema:
        choice(result, schema['enum'], name)
    return result


def validate_schema(raw):
    """Normalize the V1 bounded parameter schema. No references or executable validators."""
    fields(raw, ('type', 'properties', 'required', 'additionalProperties'))
    if raw['type'] != 'object' or raw['additionalProperties'] is not False:
        raise ContractError('参数 schema 必须禁止未声明字段')
    if type(raw['properties']) is not dict or len(raw['properties']) > 24:
        raise ContractError('参数 schema 字段数量超限')
    properties = {}
    for name, spec in raw['properties'].items():
        identifier(name, '参数名')
        fields(spec, ('type', 'description'), ('default', 'minimum', 'maximum', 'enum'))
        kind = choice(spec['type'], {'boolean', 'integer', 'decimal', 'string'}, '参数类型')
        allowed = {'default', 'minimum', 'maximum'} if kind in ('integer', 'decimal') else (
            {'default', 'enum'} if kind == 'string' else {'default'})
        fields(spec, ('type', 'description'), allowed)
        normalized = dict(type=kind, description=text(spec['description'], '参数说明', maximum=180))
        for bound in ('minimum', 'maximum'):
            if bound in spec:
                normalized[bound] = _property_value(spec[bound], name, dict(type=kind))
        if 'minimum' in normalized and 'maximum' in normalized:
            if Decimal(normalized['minimum']) > Decimal(normalized['maximum']):
                raise ContractError('参数范围的下限高于上限')
        if 'enum' in spec:
            values = spec['enum']
            if type(values) is not list or not 1 <= len(values) <= 20:
                raise ContractError('参数枚举列表无效')
            normalized['enum'] = [text(item, name, maximum=100) for item in values]
            if len(set(normalized['enum'])) != len(values):
                raise ContractError('参数枚举含重复值')
        if 'default' in spec:
            normalized['default'] = _property_value(spec['default'], name, normalized)
        properties[name] = normalized
    required = _names(raw['required'], properties.keys(), '必填参数')
    return dict(type='object', properties=properties, required=required, additionalProperties=False)


def validate_parameters(raw, schema):
    props = schema['properties']
    fields(raw, (), props)
    result = {}
    for name, spec in props.items():
        if name in raw:
            result[name] = _property_value(raw[name], name, spec)
        elif 'default' in spec:
            result[name] = spec['default']
        elif name in schema['required']:
            raise ContractError(f'缺少必填参数 {name}')
    return result


def _manifest(raw):
    required = ('schema_version', 'strategy_id', 'strategy_version', 'title', 'exposure_class', 'execution_model',
                'run_mode', 'required_market_data', 'allowed_intents', 'permissions', 'markets', 'dependencies',
                'config_schema', 'telemetry_schema', 'risk_profile_ref')
    fields(raw, required)
    model = choice(raw['execution_model'], KINDS, 'execution_model')
    allowed = _names(raw['allowed_intents'], KINDS[model], 'allowed_intents')
    data = _names(raw['required_market_data'], MARKET_DATA, 'required_market_data')
    if integer(raw['schema_version'], 'schema_version', 1, 1) != SCHEMA_VERSION or not allowed or not data:
        raise ContractError('策略协议版本、行情和意图声明不完整')
    if raw['permissions'] != ['propose_intents'] or raw['dependencies'] != [] or raw['risk_profile_ref'] != 'offline-v1':
        raise ContractError('仅允许离线意图提案权限，策略依赖必须在外部进程')
    if type(raw['markets']) is not list or not 1 <= len(raw['markets']) <= 8:
        raise ContractError('市场范围须显式声明')
    markets = [normalize_market(market) for market in raw['markets']]
    if len({tuple(market.values()) for market in markets}) != len(markets):
        raise ContractError('市场范围含重复的市场账户')
    if (model == 'target_position' and len(markets) != 1 or model == 'paired_legs' and len(markets) != 2 or
            model == 'multi_leg' and len(markets) < 3):
        raise ContractError('市场数量与执行模型不符')
    if 'INVENTORY' in allowed and (raw['run_mode'] != 'continuous' or 'inventory' not in data):
        raise ContractError('库存策略须声明持续运行及库存数据')
    return dict(schema_version=SCHEMA_VERSION, strategy_id=strategy_identifier(raw['strategy_id']),
                strategy_version=version_identifier(raw['strategy_version']), title=text(raw['title'], '策略名称', maximum=60),
                exposure_class=choice(raw['exposure_class'], EXPOSURES, 'exposure_class'), execution_model=model,
                run_mode=choice(raw['run_mode'], {'one_shot', 'continuous', 'scheduled'}, 'run_mode'),
                required_market_data=data, allowed_intents=allowed, permissions=['propose_intents'], markets=markets,
                dependencies=[], config_schema=validate_schema(raw['config_schema']),
                telemetry_schema=validate_schema(raw['telemetry_schema']), risk_profile_ref='offline-v1')


def _risk(raw):
    fields(raw, ('max_budget_usdt', 'max_order_usdt', 'leverage', 'max_data_age_seconds', 'requires_inventory',
                 'stale_action', 'recovery_action'))
    max_budget = positive_decimal(raw['max_budget_usdt'], 'max_budget_usdt')
    return dict(max_budget_usdt=max_budget, max_order_usdt=positive_decimal(
                    raw['max_order_usdt'], 'max_order_usdt', high=min(Decimal(200), Decimal(max_budget))),
                leverage=positive_decimal(raw['leverage'], 'leverage', high=Decimal(1)),
                max_data_age_seconds=integer(raw['max_data_age_seconds'], 'max_data_age_seconds', 1, 5),
                requires_inventory=boolean(raw['requires_inventory'], 'requires_inventory'),
                stale_action=choice(raw['stale_action'], {'PAUSE'}, 'stale_action'),
                recovery_action=choice(raw['recovery_action'], {'RECONCILE'}, 'recovery_action'))


def run_package_tests(package):
    results = []
    schema = package['manifest']['config_schema']
    for test in package['tests']:
        accepted = True
        try:
            validate_parameters(test['input'], schema)
        except ContractError:
            accepted = False
        correct = accepted == (test['case'] == 'valid_config')
        results.append(dict(id=test['id'], status='PASS' if correct else 'FAIL'))
    return results


def validate_package(raw):
    canonical_json(raw)
    fields(raw, PACKAGE_FIELDS)
    manifest, risk = _manifest(raw['manifest']), _risk(raw['risk'])
    if 'INVENTORY' in manifest['allowed_intents'] and not risk['requires_inventory']:
        raise ContractError('库存意图必须声明库存风险约束')
    logic, view, docs = raw['signal_logic'], raw['dashboard'], raw['documentation']
    fields(logic, ('mode', 'description'), ('interval_seconds', 'max_rounds'))
    mode = choice(logic['mode'], {'external', 'managed_inventory'}, '信号执行模式')
    normalized_logic = dict(mode=mode, description=text(logic['description'], '信号说明'))
    if mode == 'managed_inventory':
        fields(logic, ('mode', 'description', 'interval_seconds', 'max_rounds'))
        if (manifest['execution_model'] != 'paired_legs' or manifest['exposure_class'] != 'inventory_spread'
                or manifest['run_mode'] != 'continuous' or manifest['allowed_intents'] != ['INVENTORY']):
            raise ContractError('自动库存规则仅支持连续运行的库存价差策略。')
        schema = manifest['config_schema']
        for name in ('max_qty', 'min_net_bp'):
            spec = schema['properties'].get(name, {})
            if (spec.get('type') != 'decimal' or name not in schema['required'] or 'default' in spec
                    or 'minimum' not in spec or Decimal(spec['minimum']) < 0
                    or name == 'max_qty' and Decimal(spec['minimum']) == 0):
                raise ContractError('自动库存规则须由实例明确指定正数数量和非负净价差门槛。')
        normalized_logic.update(interval_seconds=integer(logic['interval_seconds'], '检查间隔（秒）', 1, 86400),
                                max_rounds=integer(logic['max_rounds'], '最大成交轮数', 1, 1000))
    else:
        fields(logic, ('mode', 'description'))
    fields(view, ('summary_metric', 'description'))
    fields(docs, ('summary', 'assumptions', 'limitations', 'change_log', 'stop_behavior'))
    metric = identifier(view['summary_metric'], '摘要指标')
    if metric not in manifest['telemetry_schema']['properties']:
        raise ContractError('摘要指标须在 telemetry_schema 中声明')
    if type(raw['tests']) is not list or not 2 <= len(raw['tests']) <= 24:
        raise ContractError('策略包至少需要正向和拒绝校验各一个测试')
    tests = []
    for row in raw['tests']:
        fields(row, ('id', 'case', 'input'))
        if type(row['input']) is not dict:
            raise ContractError('测试向量输入须为 JSON 对象')
        tests.append(dict(id=identifier(row['id'], '测试 ID'),
                          case=choice(row['case'], {'valid_config', 'invalid_config'}, '测试类型'),
                          input=deepcopy(row['input'])))
    if len({row['id'] for row in tests}) != len(tests) or len({row['case'] for row in tests}) != 2:
        raise ContractError('测试需要不同标识且同时覆盖正向和拒绝')
    package = dict(manifest=manifest, risk=risk,
                   signal_logic=normalized_logic,
                   dashboard=dict(summary_metric=metric, description=text(view['description'], '指标说明')),
                   tests=tests, documentation={key: text(value, key, maximum=1500) for key, value in docs.items()})
    failed = [row['id'] for row in run_package_tests(package) if row['status'] == 'FAIL']
    if failed:
        raise ContractError('策略包自检向量未通过：' + ', '.join(failed))
    return package


def _time(value, field):
    if type(value) not in (int, float) or not 0 <= value <= 2**53 or not math.isfinite(value):
        raise ContractError(f'{field} 须为有限的 UTC 时间戳')
    return value


def _validate_time(observed_at, expires_at, now, max_age):
    observed, expires, current = (_time(observed_at, 'observed_at'), _time(expires_at, 'expires_at'),
                                  _time(now, 'now'))
    if not 0 <= current - observed <= max_age or not current < expires <= observed + MAX_TTL:
        raise ContractError('信号已过期、早于行情时限或晚于当前时间')
    return observed, expires


def validate_signal(raw, *, now, max_age=5) -> Signal:
    fields(raw, ('id', 'instance_id', 'strategy_version', 'snapshot_id', 'source', 'observed_at', 'expires_at'))
    observed, expires = _validate_time(raw['observed_at'], raw['expires_at'], now, max_age)
    return dict(id=identifier(raw['id'], 'signal_id'), instance_id=identifier(raw['instance_id'], 'instance_id'),
                strategy_version=version_identifier(raw['strategy_version']),
                snapshot_id=identifier(raw['snapshot_id'], 'snapshot_id'),
                source=identifier(raw['source'], '信号来源'), observed_at=observed, expires_at=expires)


def _target_position(raw):
    fields(raw, ('qty', 'unit', 'limit_price', 'reason'), ('allow_reverse',))
    unit = choice(raw['unit'], {'base', 'notional', 'weight'}, 'unit')
    ceiling = Decimal(1) if unit == 'weight' else MAX_VALUE
    reason = choice(raw['reason'], {'signal', 'stop', 'take', 'time'}, 'reason')
    reverse = boolean(raw.get('allow_reverse', False), 'allow_reverse')
    if reverse and reason != 'signal':
        raise ContractError('止损、止盈或到期信号不能授权反向开仓')
    return dict(qty=decimal_text(raw['qty'], 'qty', low=-ceiling, high=ceiling), unit=unit,
                limit_price=positive_decimal(raw['limit_price'], 'limit_price'), reason=reason, allow_reverse=reverse)


def _paired(raw, markets, risk, budget, now):
    fields(raw, ('plan',))
    try:
        plan = parse_plan(raw['plan'], now)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise ContractError('双腿计划未通过既有规则') from exc
    for index, leg in enumerate(plan['legs'].values()):
        if {**{key: leg[key] for key in ('venue', 'account', 'product')},
                'instrument': leg['symbol']} != markets[index]:
            raise ContractError('双腿顺序和账户必须与固定版本的市场范围一致')
    if (Decimal(plan['target_usdt']) > Decimal(budget) or
            Decimal(plan['tranche_usdt']) > Decimal(risk['max_order_usdt']) or
            Decimal(plan['opening']['rescue_usdt']) != 0):
        raise ContractError('双腿计划超出策略限额或试图通过 Agent 提案启用补救预算')
    return dict(plan=plan)


def _multi_leg(raw, markets):
    fields(raw, ('legs',))
    if type(raw['legs']) is not list or len(raw['legs']) != len(markets):
        raise ContractError('多腿意图须与已声明市场逐项匹配')
    legs = []
    for leg, market in zip(raw['legs'], markets, strict=True):
        fields(leg, ('market', 'side', 'ratio', 'limit_price'))
        if normalize_market(leg['market']) != market:
            raise ContractError('多腿市场不在已声明范围内')
        legs.append(dict(market=market.copy(), side=choice(leg['side'], {'BUY', 'SELL'}, 'side'),
                         ratio=positive_decimal(leg['ratio'], 'ratio'),
                         limit_price=positive_decimal(leg['limit_price'], 'limit_price')))
    return dict(legs=legs)


def validate_intent(raw, instance: StrategyInstance, definition: StrategyDefinition, *, now) -> TradeIntent:
    """Only normalize a proposal. Admission, deduplication and execution live in the gateway."""
    canonical_json(raw)
    fields(raw, ('id', 'idempotency_key', 'instance_id', 'strategy_version', 'snapshot_id', 'signal_id',
                 'observed_at', 'expires_at', 'kind', 'target'))
    check_definition(definition)
    manifest, risk = definition['manifest'], definition['risk']
    if (raw['instance_id'] != instance['id'] or raw['strategy_version'] != instance['version'] or
            definition['digest'] != instance['definition_digest'] or manifest['strategy_id'] != instance['strategy_id'] or
            manifest['strategy_version'] != instance['version']):
        raise ContractError('意图必须绑定运行实例及其固定版本')
    kind = choice(raw['kind'], manifest['allowed_intents'], 'kind')
    observed, expires = _validate_time(raw['observed_at'], raw['expires_at'], now, risk['max_data_age_seconds'])
    target = raw['target']
    if kind == 'TARGET':
        target = _target_position(target)
    elif kind == 'PAIRED':
        target = _paired(target, manifest['markets'], risk, instance['budget_usdt'], now)
    elif kind == 'INVENTORY':
        fields(target, ('max_qty', 'min_net_bp'))
        target = dict(max_qty=positive_decimal(target['max_qty'], 'max_qty'),
                      min_net_bp=decimal_text(target['min_net_bp'], 'min_net_bp', low=Decimal(0), high=Decimal(100_000)))
    else:
        target = _multi_leg(target, manifest['markets'])
    return dict(id=identifier(raw['id'], 'intent_id'), idempotency_key=identifier(raw['idempotency_key'], '幂等键'),
                instance_id=identifier(raw['instance_id'], 'instance_id'),
                strategy_version=version_identifier(raw['strategy_version']), snapshot_id=identifier(raw['snapshot_id'], 'snapshot_id'),
                signal_id=identifier(raw['signal_id'], 'signal_id'), observed_at=observed, expires_at=expires,
                kind=kind, target=target)
