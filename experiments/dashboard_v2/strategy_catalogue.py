"""Read-only strategy catalogue. No strategy code is imported or evaluated."""

import ast
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from experiments.strategy_platform.contracts import digest_of, validate_package


ROOT = Path(__file__).resolve().parents[2]
PLATFORM = 'experiments/strategy_platform/platform.py'
DIRECTION = 'experiments/strategy_platform/directional.py'
INVENTORY = 'experiments/strategy_platform/inventory.py'
ENGINE = 'experiments/two_leg/engine.py'
MARKET = 'experiments/two_leg/market.py'
PROVENANCE = '本机仓库源码与配置'
OFFLINE = '平台离线执行'


@lru_cache(maxsize=128)
def _file(source):
    path = ROOT / source
    if path.resolve() != path or path.stat().st_size > 128 * 1024:
        raise ValueError('Unexpected catalogue source')
    content = path.read_bytes()
    stat = path.stat()
    return content, sha256(content).hexdigest(), datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec='seconds')


def _json(source):
    return json.loads(_file(source)[0])


@lru_cache(maxsize=32)
def _ast(source):
    return ast.parse(_file(source)[0])


def _literal(source, field):
    """Read only an explicitly requested literal or Decimal literal, never run source."""
    parts = field.split('.')
    nodes = _ast(source).body
    if len(parts) == 2:
        nodes = next(node.body for node in nodes if isinstance(node, ast.ClassDef) and node.name == parts[0])
    for node in nodes:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else ()
        if any(isinstance(target, ast.Name) and target.id == parts[-1] for target in targets):
            value = node.value
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'Decimal':
                return str(ast.literal_eval(value.args[0]))
            return ast.literal_eval(value)
    raise ValueError(f'Missing catalogue constant: {source}:{field}')


def _safe(value):
    if type(value) is float and not isfinite(value):
        return None
    if type(value) in (int, float, bool) or value is None:
        return value
    if type(value) is str and 0 < len(value) <= 160 and value.isprintable():
        return value
    if type(value) is list and len(value) <= 20 and all(type(item) is str and _safe(item) is not None for item in value):
        return value
    return None


def _rule(category, key, label, source, *, configured=None, unit='', detail='', scope, formula=None):
    _, revision, stamp = _file(source)
    return dict(category=category, id=key, label=label, configured=_safe(configured), unit=unit,
                detail=detail, scope=scope, source=source, revision=revision, sourceAt=stamp, formula=formula)


def _rules(specs, source, scope):
    return [_rule(category, key, label, source, detail=detail, scope=scope) for category, key, label, detail in specs]


def _fields(specs, source, scope, values):
    return [_rule(category, key, label, source, configured=values.get(key), unit=unit, scope=scope, detail=detail)
            for category, key, label, unit, detail in specs]


def _constants(specs, source, scope):
    return [_rule(category, key, label, source, configured=_literal(source, key), unit=unit, scope=scope, detail=detail)
            for category, key, label, unit, detail in specs]


PLATFORM_PACKS = {
    'directional-target': ('directional', '主动目标仓位'),
    'two-leg-v1': ('paired', '双腿价差与资金费'),
    'openai-inventory': ('inventory', 'OpenAI 跨所库存价差 · 平台示例'),
}
PLATFORM_FIELDS = {
    'allow_reverse': ('logic', '允许反转', ''), 'target_usdt': ('capital', '配平目标', 'USDT'),
    'tranche_usdt': ('capital', '执行组上限', 'USDT'), 'edge_bp': ('logic', '示例开仓价差门槛', 'BP'),
    'floor_bp': ('logic', '最低配平线 F', 'BP'),
    'opening_rescue_limit_usdt': ('risk', '开仓补救预算', 'USDT'),
    'closing_rescue_limit_usdt': ('risk', '平仓补救预算', 'USDT'),
    'max_qty': ('capital', '每轮数量上限', '份'), 'min_net_bp': ('logic', '基础扣费价差门槛', 'BP'),
    'fixture_comparable': ('data', '合成市场可比性', ''),
}


def _bp_rules(scope):
    return _constants((
        ('logic', 'InventoryBPPolicy.min_bp', '动态 BP 下限', 'BP', '预测失衡改善或不变时使用。'),
        ('logic', 'InventoryBPPolicy.max_bp', '动态 BP 上限', 'BP', '软保护，上限并非锁仓。'),
        ('capital', 'InventoryBPPolicy.reserve_ratio', '软保护库存比例', '比例', '越接近此比例，恶化方向的门槛越高。'),
        ('logic', 'InventoryBPPolicy.curve_power', '门槛曲线指数', '', ''),
    ), INVENTORY, scope) + [_rule('logic', 'post-fill-bp', '成交后库存动态 BP', INVENTORY, scope=scope,
        detail='同量 1:1 模型。按拟成交数量计算新占比。比较成交前后偏离 50% 的绝对幅度，跨越均衡点也参与比较。',
        formula='w′ = 预计 Bitget 库存 / 两地总库存\nz = min(1, |w′ − 0.5| / (0.5 − reserve_ratio))\n偏离增大时：min_bp + (max_bp − min_bp) × z^curve_power\n其余情况：min_bp\n扣费净价差必须严格大于动态门槛。')]


def _platform_entry(key, spec):
    kind, title = spec
    path = f'experiments/strategy_platform/examples/{key}.json'
    pack = _json(path)
    manifest, risk = pack['manifest'], pack['risk']
    if manifest['strategy_id'] != key:
        raise ValueError('Catalogue definition ID mismatch')
    scope = '平台包默认值'
    rules = [
        _rule(category, param, label, path, configured=schema.get('default'), detail=schema.get('description', ''),
              unit=unit, scope=scope)
        for param, schema in manifest['config_schema']['properties'].items()
        for category, label, unit in (PLATFORM_FIELDS.get(param, ('logic', param, '')),)
    ]
    rules += _fields((
        ('capital', 'max_budget_usdt', '包声明预算上限', 'USDT', '实际预算由具体实例另行绑定。'),
        ('capital', 'max_order_usdt', '实例订单上限', 'USDT', '固定版本绑定值，最终还受原生订单上限和市场限制。'),
        ('capital', 'leverage', '策略杠杆限制', '倍', ''),
        ('risk', 'requires_inventory', '要求独立库存', '', ''),
        ('risk', 'stale_action', '过期处理声明', '', ''),
        ('risk', 'recovery_action', '恢复处理声明', '', ''),
        ('data', 'max_data_age_seconds', '包声明数据时限', '秒', '计划器另行核验盘口及账户有效性。'),
    ), path, scope, risk)
    rules += [_rule('execution', 'markets', '包声明的账户范围', path, scope=scope,
                    configured=[f"{m['venue']} · {m['instrument']} · {m['product']}" for m in manifest['markets']])]
    rules += _rules((
        ('risk', 'single-active', '唯一活跃计划与冻结', '只允许一个活动计划。恢复期间、暂停状态或有未清订单时限制新增风险；重新查询订单与账户后才能恢复。'),
        ('logic', 'intent-expiry', '意图有效期与去重', '到期意图不派发。标识及已处理信号由平台持久化核对。'),
        ('capital', 'reservations', '预算与余额预留', '检查已持仓与在途占用、账户可用资金；额度不足则等待或拒绝。'),
        ('execution', 'native', 'Nautilus 原生离线撮合', '可成交深度、价格保护、交易所最小额与精度共同约束；查询原订单处理未知状态。'),
    ), PLATFORM, OFFLINE)
    rules += _constants((('capital', 'HARD_CAP', '底座单笔硬上限', 'USDT', '市场可进一步降低上限。'),), MARKET, OFFLINE)
    if kind == 'directional':
        rules += _rules((
            ('logic', 'target-signal', '目标仓位与退出信号', '外部信号提交有符号目标、单位、限价和有效期。STOP、TAKE、TIME 只允许减少已有仓位。策略自身没有内置价格指标。'),
            ('risk', 'reverse', '反转与风险价格', '实例与当次普通信号必须同时授权反转；先确认原仓归零。以限价和最佳卖价的较高者估算名义风险。'),
            ('execution', 'limit-ioc', '限价 IOC 与分批', '按目标差额、可成交深度、单笔上限与市场精度分批。每次以实际确认仓位重新计算。'),
        ), DIRECTION, OFFLINE)
    elif kind == 'paired':
        rules += _constants((
            ('data', 'MAX_AGE', '对账快照最大有效期', '秒', ''),
            ('risk', 'MANUAL_AFTER', '未配平转人工处理等待', '秒', '持续未配平时冻结新增组并触发人工处置。'),
        ), ENGINE, OFFLINE)
        rules += _constants((('risk', 'MAX_RESCUE_FRACTION', '补救额外让价上限', '比例', '同时受剩余补救预算限制。'),), MARKET, OFFLINE)
        rules += _rules((
            ('logic', 'paired-stages', '开仓、持仓与人工发起平仓', '开仓与退出分别提交签名 BP 和最低配平线。平仓反向执行，独立授权及预算。'),
            ('execution', 'paired-quantity', '串行配平与零头累计', '同组按首腿实际成交与迟到成交计算第二腿余量，低于最小额在同组累计。尚未配平时不启动下一组。'),
            ('risk', 'paired-cancel', '撤单与订单未知', '首腿撤单逻辑最多两次已受限尝试。结果未知时查询原单与成交证据，无法确认则冻结。'),
            ('data', 'paired-book', '同步与盘口有效性', '开仓、配平及退出核验时间、盘口深度、规格和确认仓位；数据不足时停止新增。'),
        ), ENGINE, OFFLINE)
    else:
        rules += _bp_rules(OFFLINE)
        rules += _constants((
            ('execution', 'FEE_RATE', '合成盘口单边费用', '比例', '平台示例费用，区别于真实交易所成交费用。'),
            ('execution', 'LOT', '示例数量步进', '份', ''),
        ), INVENTORY, OFFLINE)
        rules += _rules((
            ('execution', 'sell-then-buy', '先卖后买与剩余敞口', '第一腿为带价格保护的卖出 IOC。依据首腿实际成交量配平买入，第二腿服从基础净价差保护。'),
            ('capital', 'independent-inventory', '两市场库存、现金独立', '预留买方现金及费用，只允许卖方已有可用库存。禁止使用另一市场余额补足。'),
            ('data', 'synthetic-market', '合成市场与数据失效', '仅使用固定合成市场。盘口不可比、断开、过期或深度不足时阻断。'),
        ), INVENTORY, OFFLINE)
    return dict(id=key, definitionId=key, version=manifest['strategy_version'], name=title, kind=kind,
                summary=pack['documentation']['summary'], catalogueOnly=True, runStatus='NOT_DEPLOYED',
                riskStatus='UNKNOWN', dataStatus='UNAVAILABLE', environment='离线示例 · 无运行实例',
                implementation='平台离线示例', source=PROVENANCE, configDigest=_file(path)[1],
                packageDigest=digest_of(validate_package(pack)), rules=rules)


@lru_cache(maxsize=1)
def strategy_catalogue():
    return [_platform_entry(key, spec) for key, spec in PLATFORM_PACKS.items()]
