"""Discoverable inputs for the strategy SDK's validate_signal / validate_intent contract."""

from experiments.strategy_platform.contracts import MAX_TTL, PRODUCTS, VENUES
from experiments.two_leg.model import CAP, VENUES as PAIR_VENUES


def _object(properties, *, optional=(), description=None):
    value = dict(type='object', properties=properties, required=[key for key in properties if key not in optional],
                 additionalProperties=False)
    if description:
        value['description'] = description
    return value


def _choice(values):
    return dict(type='string', enum=list(values))


_ID = dict(type='string', pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
_VERSION = dict(type='string', pattern=r'^(0|[1-9][0-9]{0,3})(\.(0|[1-9][0-9]{0,3})){2}$')
_STAMP = dict(type='number', minimum=0, maximum=2**53)
_DECIMAL = {'anyOf': [dict(type='string', maxLength=32, pattern=r'^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$'),
                      {'type': 'integer'}]}
_PLAN_AMOUNT = {'anyOf': [dict(type='string', pattern=r'^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$'),
                          {'type': 'number'}]}
_TIME_AND_BINDING = {
    'instance_id': _ID | dict(description='使用 get_strategy_instance 返回的 instance.id。'),
    'strategy_version': _VERSION | dict(description='取同一个 instance.version。'),
    'snapshot_id': _ID | dict(description='从刚读取的同一 instance.simulation.snapshotId 原样复制。'),
    'observed_at': _STAMP | dict(description='从同次 instance.simulation.observedAt 原样复制，UTC Unix 秒，保留小数。'),
    'expires_at': _STAMP | dict(description=f'UTC Unix 秒。须晚于当前时间，且至多为 observed_at 加 {MAX_TTL} 秒。'),
}

SIGNAL = _object({
    'id': _ID | dict(description='本次真实信号的唯一标识；重试沿用。'),
    **_TIME_AND_BINDING,
    'source': _ID | dict(description='实际发出策略信号的来源标识。'),
}, description='同一信号与意图须共享实例、版本、快照和两个时间字段；按策略 max_data_age_seconds 提交。')

_TARGET = _object({
    'qty': _DECIMAL | dict(description='策略确定的目标净持仓；weight 使用 -1 至 1 的预算比例。'),
    'unit': _choice(('base', 'notional', 'weight')),
    'limit_price': _DECIMAL | dict(description='策略确定的正数委托限价。'),
    'reason': _choice(('signal', 'stop', 'take', 'time')),
    'allow_reverse': dict(type='boolean', description='只有 signal 且实例参数允许时才可反向。'),
}, optional=('allow_reverse',))
_INVENTORY = _object({
    'max_qty': _DECIMAL | dict(description='本轮正数最大标的数量，不得超过保存的实例参数。'),
    'min_net_bp': _DECIMAL | dict(description='策略的最低净价差，0 至 100000 BP，不得低于保存的门槛。'),
})
_PAIR_LEG = _object({
    'venue': _choice(sorted(PAIR_VENUES)), 'account': dict(type='string', pattern=r'^[A-Za-z0-9_-]{1,40}$'),
    'product': _choice(sorted(PRODUCTS)), 'symbol': dict(type='string', pattern=r'^[A-Z0-9]{2,16}/[A-Z0-9]{2,16}$'),
    'side': _choice(('BUY', 'SELL')),
})
_OPENING = _object({
    'edge_bp': _PLAN_AMOUNT | dict(description='本轮开仓价差门槛，使用实例已批准的范围，协议范围 -9999.9999 至 100000 BP。'),
    'floor_bp': _PLAN_AMOUNT | dict(description='首腿成交后配平的价差底线，协议范围 -9999.9999 至 100000 BP。'),
    'floor_enabled': {'const': True},
    'rescue_usdt': {'anyOf': [{'const': 0}, {'type': 'string', 'pattern': r'^[+-]?(?:0+(?:\.0+)?|\.0+)$'}],
                    'description': 'Agent 提案只能提交零补救额度。所有者在本机页面单独调整。'},
}, optional=('floor_enabled', 'rescue_usdt'))
_PAIRED = _object({'plan': _object({
    'name': dict(type='string', minLength=1, maxLength=60), 'kind': _choice(('FUNDING', 'SPREAD')),
    'target_usdt': _PLAN_AMOUNT | dict(description='正数单侧配平目标，不得超过实例预算与固定目标。'),
    'tranche_usdt': _PLAN_AMOUNT | dict(description=f'策略设定的正数单组上限，须在实例和风控额度内，协议最高 {CAP} USDT。'),
    'legs': _object({'A': _PAIR_LEG, 'B': _PAIR_LEG},
                    description='按 get_strategy 返回的 package.manifest.markets 顺序取 A、B。各腿 symbol 为对应 instrument，两腿方向相反。'),
    'opening': _OPENING,
    'expires_at': {'anyOf': [_STAMP, {'type': 'null'}], 'description': '计划自身有效期，可选 UTC Unix 秒。'},
    'display_currency': _choice(('USDT', 'USD')),
}, optional=('tranche_usdt', 'expires_at', 'display_currency'))})
_MULTI_LEG = _object({'legs': dict(type='array', minItems=3, maxItems=8, items=_object({
    'market': _object({'venue': _choice(sorted(VENUES)), 'account': _ID, 'instrument': {'type': 'string'},
                       'product': _choice(sorted(PRODUCTS))}),
    'side': _choice(('BUY', 'SELL')), 'ratio': _DECIMAL, 'limit_price': _DECIMAL,
}), description='严格沿用固定版本的市场顺序，ratio 和 limit_price 为正数。目前通用多腿只可保存和校验。')})
_TARGETS = {'TARGET': _TARGET, 'PAIRED': _PAIRED, 'INVENTORY': _INVENTORY, 'MULTI_LEG': _MULTI_LEG}

INTENT = _object({
    'id': _ID | dict(description='这次交易意图的唯一标识。'),
    'idempotency_key': _ID | dict(description='同一实例的同一次意图使用稳定键。丢失回包时连同信号、标识、时间和内容原样重提。'),
    'signal_id': _ID | dict(description='等于同次 signal.id。'), **_TIME_AND_BINDING,
    'kind': _choice(_TARGETS) | dict(description='取 instance.simulation.signalInput.intentKind，选择对应的 target 结构。'),
    'target': dict(type='object', description='策略计算的执行目标。各意图的字段见 oneOf。'),
})
INTENT['oneOf'] = [
    dict(title=kind, properties={'kind': {'const': kind}, 'target': target}) for kind, target in _TARGETS.items()
]
